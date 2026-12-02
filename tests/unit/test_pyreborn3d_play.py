"""Controls, glide, chat and the play frame of the 3D client: pure logic, no window and no GL."""
from __future__ import annotations

import math
import subprocess
import sys
from types import SimpleNamespace

import pytest

from pyreborn3d import chat, controls, demo, motion, play
from pyreborn3d.controls import (Controller, InputState, MODE_FIRST, MODE_FREE, MODE_THIRD, sample_terrain,
                                 scale_for, world_extent)


class FakeTerrain:
    """A terrain over a function of the square corner; chunks present are a set of (cx, cy)."""

    def __init__(self, fn=lambda sx, sy: 10.0, square=8, holes=(), chunks=None):
        self.square_size = square
        self.fn, self.holes = fn, set(holes)
        self.chunks = {(cx, cy): True for cx in range(16) for cy in range(16)} if chunks is None else chunks

    @property
    def origin(self):
        return (-128.0 * self.square_size, -128.0 * self.square_size)

    def _here(self, sx, sy):
        return 0 <= sx < 256 and 0 <= sy < 256 and (sx // 16, sy // 16) in self.chunks

    def height(self, sx, sy):
        return self.fn(sx, sy) if self._here(sx, sy) else None

    def is_hole(self, sx, sy):
        return ((sx, sy) in self.holes) if self._here(sx, sy) else None


def world_xy(terrain, sx, sy):
    ox, oy = terrain.origin
    return ox + sx * terrain.square_size, oy + sy * terrain.square_size


# -- terrain sampling ----------------------------------------------------------------------------------------

def test_bilinear_height_between_corners():
    t = FakeTerrain(fn=lambda sx, sy: sx * 1.0)          # a ramp along x, 1 unit per square
    x, y = world_xy(t, 40, 40)
    assert sample_terrain(t, x, y) == (40.0, controls.OK)
    assert sample_terrain(t, x + 4, y + 3).height == pytest.approx(40.5)    # half a square east


def test_hole_has_no_floor_and_neighbours_do():
    t = FakeTerrain(holes={(40, 40)})
    x, y = world_xy(t, 40, 40)
    assert sample_terrain(t, x + 1, y + 1) == (None, controls.HOLE)
    assert sample_terrain(t, x - 4, y + 1).status == controls.OK


def test_missing_chunk_and_chunk_edge():
    t = FakeTerrain(chunks={(8, 8)})                     # squares 128..143 only
    x, y = world_xy(t, 130, 130)
    assert sample_terrain(t, x, y).status == controls.OK
    # on the last cell of the chunk the next corner lives in a chunk that has not arrived
    ex, ey = world_xy(t, 143, 130)
    assert sample_terrain(t, ex + 1, ey).status == controls.MISSING
    mx, my = world_xy(t, 10, 10)
    assert sample_terrain(t, mx, my).status == controls.MISSING


def test_outside_none_and_non_finite():
    t = FakeTerrain()
    assert sample_terrain(t, 1e9, 0).status == controls.OUTSIDE
    assert sample_terrain(t, -1e9, 0).status == controls.OUTSIDE
    assert sample_terrain(t, math.nan, 0).status == controls.NONE
    assert sample_terrain(t, 0, math.inf).status == controls.NONE
    assert sample_terrain(None, 0, 0).status == controls.NONE
    assert sample_terrain(FakeTerrain(square=0), 0, 0).status == controls.NONE
    assert sample_terrain(FakeTerrain(chunks={}), 0, 0).status == controls.NONE
    assert sample_terrain(t, "x", 0).status == controls.NONE


# -- scale -----------------------------------------------------------------------------------------------------

def test_scale_follows_the_scene_not_a_constant():
    small, big = scale_for(20.0), scale_for(2048.0)
    assert small.height == pytest.approx(0.4, abs=0.1)         # the third-party scene: about 20 units, 0.44 tall
    assert big.height == pytest.approx(40.96, rel=0.01)
    assert big.walk_speed / small.walk_speed == pytest.approx(big.height / small.height)
    assert scale_for(math.nan).height >= controls.MIN_CHARACTER_HEIGHT
    assert scale_for(1e12).height == controls.MAX_CHARACTER_HEIGHT
    assert small.run_speed > small.walk_speed and small.jump_speed > 0


def test_world_extent_from_terrain_or_objects():
    obj = lambda p: SimpleNamespace(class_name="GameObject", position=p)    # noqa: E731
    w = SimpleNamespace(terrain=SimpleNamespace(square_size=0),
                        objects={1: obj((0, 0, 0)), 2: obj((20, 0, 0)), 3: obj((math.nan, 0, 0))})
    assert world_extent(w) == pytest.approx(20.0)
    assert world_extent(SimpleNamespace(terrain=None, objects={})) == controls.MIN_EXTENT
    # a terrain world is measured in metres: a person, not a fiftieth of 2048
    big = SimpleNamespace(terrain=SimpleNamespace(square_size=8), objects={})
    assert controls.world_scale(big).height == controls.PERSON_HEIGHT_M
    assert controls.world_scale(big).run_speed < 40.0            # under pygserver's own speed limit
    assert controls.world_scale(w).height == pytest.approx(0.4)


# -- walking -----------------------------------------------------------------------------------------------------

def run(ctl, inp, seconds, terrain=None, dt=0.02, **kw):
    pose = None
    for _ in range(int(seconds / dt)):
        pose = ctl.update(dt, inp, terrain, **kw)
    return pose


def standing(terrain, sx=128, sy=128, mode=MODE_FIRST):
    sc = controls.scale_for_height(controls.PERSON_HEIGHT_M)
    x, y = world_xy(terrain, sx, sy)
    ctl = Controller(sc, (x, y, 10.0))
    ctl.set_mode(mode)
    ctl.grounded = True
    return ctl, sc


def test_walk_follows_terrain_height():
    t = FakeTerrain(fn=lambda sx, sy: 10.0 + 0.2 * sy)       # slopes up toward +y
    ctl, sc = standing(t)
    inp = InputState()
    inp.set_move(forward=1.0)
    pose = run(ctl, inp, 1.0, t)
    assert pose.moved and pose.grounded and pose.ground == controls.OK
    expect = sample_terrain(t, pose.position[0], pose.position[1]).height
    assert pose.position[2] == pytest.approx(expect)
    assert pose.position[1] > world_xy(t, 128, 128)[1]
    assert pose.eye[2] == pytest.approx(pose.position[2] + sc.eye_height)      # first person eye


def test_speed_scales_with_the_scene_and_run_is_faster():
    dists = []
    for square in (1, 8):
        t = FakeTerrain(square=square)
        ctl, sc = standing(t)
        inp = InputState()
        inp.set_move(forward=1.0)
        p0 = ctl.position
        p1 = run(ctl, inp, 0.5, t).position
        dists.append(math.dist(p0[:2], p1[:2]) / sc.height)
    assert dists[0] == pytest.approx(dists[1], rel=0.01)       # the same number of heights per second
    t = FakeTerrain()
    ctl, sc = standing(t)
    inp = InputState()
    inp.set_move(forward=1.0)
    inp.run = True
    p = run(ctl, inp, 0.5, t).position
    assert math.dist(p[:2], world_xy(t, 128, 128)) == pytest.approx(sc.run_speed * 0.5, rel=0.01)


def test_diagonal_is_not_faster_and_yaw_sets_direction():
    t = FakeTerrain()
    ctl, sc = standing(t)
    inp = InputState()
    inp.set_move(forward=1.0, strafe=1.0)
    p = run(ctl, inp, 0.5, t).position
    assert math.dist(p[:2], world_xy(t, 128, 128)) == pytest.approx(sc.walk_speed * 0.5, rel=0.01)
    ctl2, _ = standing(t)
    ctl2.yaw = math.pi / 2                                       # facing +x
    inp = InputState()
    inp.set_move(forward=1.0)
    p = run(ctl2, inp, 0.5, t).position
    x0, y0 = world_xy(t, 128, 128)
    assert p[0] > x0 + 1 and abs(p[1] - y0) < 1e-6


def test_wall_blocks_but_slope_does_not():
    t = FakeTerrain(fn=lambda sx, sy: 10.0 if sy < 130 else 10.0 + 500.0)     # a cliff at sy 130
    ctl, sc = standing(t, sy=120)
    inp = InputState()
    inp.set_move(forward=1.0)
    p = run(ctl, inp, 3.0, t).position
    assert p[1] < world_xy(t, 128, 130)[1]
    gentle = FakeTerrain(fn=lambda sx, sy: 10.0 + 0.05 * sy)
    ctl, sc = standing(gentle, sy=120)
    p = run(ctl, inp, 1.0, gentle).position
    assert p[1] > world_xy(gentle, 128, 120)[1] + 1


def test_gravity_and_jump():
    t = FakeTerrain()
    ctl, sc = standing(t)
    ctl.position = (ctl.position[0], ctl.position[1], 10.0 + 20 * sc.height)
    ctl.grounded = False
    pose = run(ctl, InputState(), 3.0, t)
    assert pose.grounded and pose.position[2] == pytest.approx(10.0)
    inp = InputState()
    inp.jump = True
    pose = ctl.update(0.02, inp, t)
    assert not pose.grounded and pose.position[2] > 10.0
    inp.jump = False
    top = max(run(ctl, inp, 0.02, t).position[2] for _ in range(200))
    assert 10.0 + 0.3 * sc.height < top < 10.0 + 1.2 * sc.height
    assert run(ctl, inp, 3.0, t).grounded


def test_hole_makes_the_walker_fall_and_return():
    t = FakeTerrain(holes={(128, 128), (127, 128), (128, 127), (127, 127)})
    ctl, sc = standing(t)
    x, y = world_xy(t, 128, 128)
    ctl.position = (x + 1, y + 1, 10.0)
    ctl.last_solid_z = 10.0
    inp = InputState()
    pose = ctl.update(0.02, inp, t)
    assert pose.ground == controls.HOLE and not pose.grounded
    seen = [run(ctl, inp, 0.05, t).position[2] for _ in range(400)]
    assert min(seen) < 10.0 - 10 * sc.height                  # it fell
    floor = 10.0 - controls.FALL_LIMIT_HEIGHTS * sc.height
    assert min(seen) >= floor - 1e-9                          # and came to rest on the floor value, not below it
    assert seen[-1] == pytest.approx(floor)


def test_missing_chunk_holds_height_and_does_not_fall():
    t = FakeTerrain(chunks={(8, 8)})
    x, y = world_xy(t, 10, 10)                                # in a chunk that is not there
    ctl = Controller(scale_for(2048.0), (x, y, 77.0))
    ctl.mode = MODE_FIRST
    pose = run(ctl, InputState(), 2.0, t)
    assert pose.ground == controls.MISSING and pose.position[2] == 77.0


def test_no_terrain_flat_plane_and_elevator():
    ctl = Controller(scale_for(20.0), (0.0, 0.0, 5.0))
    ctl.mode = MODE_FIRST
    inp = InputState()
    assert run(ctl, inp, 1.0, None).position[2] == 5.0
    inp.set_move(vertical=1.0)
    assert run(ctl, inp, 0.5, None).position[2] > 5.0


def test_walker_stays_inside_the_terrain():
    t = FakeTerrain()
    ctl, sc = standing(t, sx=254)
    ctl.yaw = math.pi / 2
    inp = InputState()
    inp.set_move(forward=1.0)
    pose = run(ctl, inp, 5.0, t)
    assert pose.position[0] <= controls.terrain_bounds(t)[2] + 1e-9


# -- camera modes --------------------------------------------------------------------------------------------------

def test_first_third_and_free_modes():
    t = FakeTerrain()
    ctl, sc = standing(t, mode=MODE_FIRST)
    pose = ctl.update(0.02, InputState(), t)
    assert not pose.avatar_visible and pose.eye[:2] == pose.position[:2]
    ctl.set_mode(MODE_THIRD)
    pose = ctl.update(0.02, InputState(), t)
    assert pose.avatar_visible
    behind = math.dist(pose.eye[:2], pose.position[:2])
    assert 0.5 * sc.chase_distance < behind <= sc.chase_distance        # behind: yaw 0 faces +y, eye is south
    assert pose.eye[1] < pose.position[1]
    ctl.set_mode(MODE_FREE)
    inp = InputState()
    inp.set_move(forward=1.0)
    start = ctl.update(0.0, inp, t)
    own = start.position
    moved = run(ctl, inp, 0.5, t)
    assert moved.position == own and not moved.moved           # the own object stays; only the camera flies
    assert math.dist(moved.eye, start.eye) == pytest.approx(sc.fly_speed * 0.5, rel=0.02)


def test_third_person_eye_stays_above_ground():
    t = FakeTerrain(fn=lambda sx, sy: 10.0 + (60.0 if sy < 126 else 0.0))    # a ridge behind the walker
    ctl, sc = standing(t, sy=128, mode=MODE_THIRD)
    ctl.position = (ctl.position[0], ctl.position[1], 10.0)
    pose = ctl.update(0.0, InputState(), t)
    ground = sample_terrain(t, pose.eye[0], pose.eye[1]).height
    assert pose.eye[2] >= ground + sc.chase_clearance - 1e-9


def test_tab_cycles_and_camera_control_object_flies():
    t = FakeTerrain()
    ctl, sc = standing(t, mode=MODE_FIRST)
    inp = InputState()
    inp.request_cycle_camera()
    ctl.update(0.02, inp, t)
    assert ctl.mode == MODE_THIRD
    inp.request_cycle_camera()
    ctl.update(0.02, inp, t)
    assert ctl.mode == MODE_FREE
    inp.request_cycle_camera()
    ctl.update(0.02, inp, t)
    assert ctl.mode == MODE_FIRST
    cam = Controller(scale_for(20.0), (1.0, 2.0, 3.0), own_is_camera=True)
    inp = InputState()
    inp.set_move(forward=1.0)
    inp.request_cycle_camera()                                  # ignored: the control object IS the eye
    pose = run(cam, inp, 0.5, None, own_is_camera=True)
    assert cam.mode == MODE_FREE and pose.moved and not pose.avatar_visible
    assert pose.position == pose.eye
    # 25 ticks of 0.02 s straight ahead (yaw 0 faces +y, pitch 0) at the fly speed, from where it was seated
    assert pose.position == pytest.approx((1.0, 2.0 + cam.scale.fly_speed * 0.5, 3.0))


def test_mouse_look_clamps_pitch_and_wraps_yaw():
    ctl = Controller(scale_for(20.0))
    ctl.set_mode(MODE_FREE)                                      # third person has its own, tighter clamp
    inp = InputState()
    inp.add_look(7.0, 5.0)
    pose = ctl.update(0.02, inp, None)
    assert pose.eye_pitch == pytest.approx(controls.PITCH_LIMIT)
    assert 0 <= pose.yaw < math.tau


def test_non_finite_inputs_change_nothing():
    t = FakeTerrain()
    ctl, sc = standing(t)
    before = ctl.position
    inp = InputState()
    inp.set_move(forward=math.nan, strafe=math.inf, turn="x", vertical=None)
    inp.add_look(math.nan, math.inf)
    for dt in (math.nan, math.inf, -1.0, 0.0, None, "bad"):
        pose = ctl.update(dt, inp, t)
        assert pose.position == before and all(math.isfinite(c) for c in pose.eye)
    assert inp.forward == 0.0 and inp.strafe == 0.0 and inp.turn == 0.0
    ctl.place((math.nan, 1.0, 2.0))
    assert all(math.isfinite(c) for c in ctl.position)
    big = ctl.update(1e9, InputState(), t)                      # a stall counts as at most MAX_DT
    assert all(math.isfinite(c) for c in big.eye)


def test_place_reseats_and_falls_to_ground():
    t = FakeTerrain()
    ctl, sc = standing(t)
    x, y = world_xy(t, 100, 100)
    ctl.place((x, y, 100.0))
    assert not ctl.grounded
    pose = run(ctl, InputState(), 5.0, t)
    assert pose.grounded and pose.position[:2] == (x, y) and pose.position[2] == pytest.approx(10.0)


# -- chat entry and sanitising ----------------------------------------------------------------------------------

def test_chat_entry_state_machine():
    e = chat.ChatEntry()
    e.insert("ignored")                                          # closed: nothing is typed
    assert e.buffer == "" and e.display() == ""
    e.open()
    for ch in "hi there":
        e.insert(ch)
    e.backspace()
    assert e.display() == "> hi ther_"
    assert e.submit() == "hi ther" and not e.active
    e.open()
    assert e.submit() is None and not e.active                   # empty: closes, sends nothing
    e.open()
    e.insert("draft")
    e.cancel()
    assert not e.active and e.buffer == "" and e.submit() is None
    e.backspace()
    assert e.buffer == ""


def test_chat_entry_caps_and_filters():
    e = chat.ChatEntry()
    e.open()
    e.insert("a" * 500)
    assert len(e.buffer) == chat.LINE_MAX
    e.insert("more")
    assert len(e.buffer) == chat.LINE_MAX
    e.cancel()
    e.open()
    e.insert("x\x00y\x1b[0m\n\tz‮")
    assert e.buffer == "xy[0m  z"


def test_compose_line():
    assert chat.compose_line("  a \n\t b  ") == "a b"
    assert chat.compose_line(None) == "" and chat.compose_line(b"\xff\xfehi") == "hi"
    long = chat.compose_line("word " * 100)
    assert len(long) <= chat.LINE_MAX and long.endswith("...")
    assert chat.compose_line(12345) == "12345"


def test_chatlog_observes_changes_and_ages_out():
    log = chat.ChatLog(lines=3, ttl=10.0)
    objs = {1: SimpleNamespace(chat="", nickname="ann", name="Player_ann"),
            2: SimpleNamespace(chat="hello", nickname="", name="bob")}
    assert log.observe(objs, 0.0) == 1
    assert log.observe(objs, 1.0) == 0                           # unchanged: no repeat
    objs[1].chat = "hi\x00 there"
    assert log.observe(objs, 2.0) == 1
    assert log.visible(2.0) == ["bob: hello", "ann: hi there"]
    objs[1].chat = ""
    log.observe(objs, 3.0)
    objs[1].chat = "again"
    log.observe(objs, 4.0)
    assert log.visible(4.0)[-1] == "ann: again"
    assert log.visible(12.5) == ["ann: again"]                    # the older lines aged out (ttl 10 s)
    assert log.visible(math.nan) == [] and len(log.lines) <= 3
    log.observe({}, 5.0)
    assert log._seen == {}


def test_chatlog_skips_own_and_bounds_a_flood():
    log = chat.ChatLog()
    objs = {i: SimpleNamespace(chat="line %d" % i, nickname="n", name="") for i in range(200)}
    assert log.observe(objs, 0.0, skip_index=5) == chat.MAX_NEW_PER_SWEEP
    assert all("line 5" != t.split(": ", 1)[1] for _a, t in log.lines)


# -- glide ----------------------------------------------------------------------------------------------------------

def test_glide_is_smooth_between_10hz_updates():
    m = motion.MotionTracker(snap_distance=100.0)
    pos, _ = m.position(1, (0.0, 0.0, 0.0), 0.0, 0.0)
    xs = []
    for k in range(1, 11):                                      # the target steps 1 unit every 0.1 s
        for f in range(6):
            now = (k - 1) * 0.1 + f / 60.0 + 0.1
            p, _ = m.position(1, (float(k), 0.0, 0.0), 0.0, now)
            xs.append(p[0])
    steps = [b - a for a, b in zip(xs, xs[1:])]
    assert max(steps) < 0.5 and min(steps) >= 0.0               # no jump of a whole update, never backwards
    assert xs[-1] == pytest.approx(10.0, abs=1.01)


def test_glide_snaps_on_teleport_and_stale():
    m = motion.MotionTracker(snap_distance=50.0)
    m.position(1, (0.0, 0.0, 0.0), 0.0, 0.0)
    p, _ = m.position(1, (500.0, 0.0, 0.0), 0.0, 0.1)
    assert p == (500.0, 0.0, 0.0) and m.snaps == 1
    p, _ = m.position(1, (501.0, 0.0, 0.0), 0.0, 10.0)           # silent for 10 s: snap, do not glide
    assert p == (501.0, 0.0, 0.0) and m.snaps == 2


def test_extrapolation_is_bounded():
    m = motion.MotionTracker(snap_distance=100.0)
    m.position(1, (0.0, 0.0, 0.0), 0.0, 0.0)
    m.position(1, (1.0, 0.0, 0.0), 0.0, 0.1)
    far = [m.position(1, (1.0, 0.0, 0.0), 0.0, 0.2 + k)[0][0] for k in range(5)]
    assert max(far) <= 1.0 + 1.0 + 1e-9                          # at most one more step, however late
    assert far[-1] == pytest.approx(1.0)                         # and a stopped object settles on its server position
    assert far[-1] <= 1.0 + motion.MAX_EXTRAPOLATE_S * 10.0 + 1e-9


def test_glide_angle_takes_the_short_way_and_inputs_are_checked():
    m = motion.MotionTracker()
    m.position(1, (0, 0, 0), 6.2, 0.0)
    _p, a = m.position(1, (0, 0, 0), 0.1, 0.1)                   # 6.2 -> 0.1 crosses the wrap
    assert a > 6.0 or a < 0.2                                    # never swings back through 3 rad
    _p, a = m.position(1, (0, 0, 0), 0.2, 0.15)
    assert a > 6.0 or a < 0.3
    p, a = m.position(2, (math.nan, 0, 0), 0.0, 0.0)
    assert math.isnan(p[0]) and a == 0.0 and len(m) == 1
    p, a = m.position(1, (0, 0, 0), math.nan, 0.0)
    assert a == 0.0
    m.prune([])
    assert len(m) == 0


# -- demo and the play frame -----------------------------------------------------------------------------------------

def test_chat_demo_types_through_the_entry():
    d = demo.DemoScript("chat", 8.0)
    inp = InputState()
    lines = []
    for k in range(0, 90):
        line = d.drive(inp, k * 0.1)
        if line:
            lines.append(line)
    assert lines == list(demo.CHAT_LINES)
    assert d.finished(8.0) and d.drive(inp, 9.0) is None
    with pytest.raises(ValueError):
        demo.DemoScript("jig")


class FakeSession:
    """Just enough of Session3D for Play."""

    def __init__(self, terrain=None, control_class="GameObject"):
        self.world = SimpleNamespace(terrain=terrain or SimpleNamespace(square_size=0), objects={}, control_index=1,
                                     control_class=control_class, camera_index=-1)
        self.world.control_object = SimpleNamespace(index=1, class_name=control_class, position=(0.0, 0.0, 5.0),
                                                    nickname="me", name="Player_me", chat="")
        self.world.objects[1] = self.world.control_object
        self.finished = False
        self.reports, self.said, self.cleared = [], [], 0
        self.own_states = []

    def set_own_transform(self, position, yaw):
        self.world.control_object.position = position
        self.reports.append((position, yaw))

    def server_move(self, position):
        """The server sent a position for the own object (what Session3D.step records)."""
        self.world.control_object.position = position
        self.own_states.append(position)

    def take_own_states(self):
        out, self.own_states = self.own_states, []
        return out

    def say(self, text):
        line = chat.compose_line(text)
        if line:
            self.said.append(line)
        return line

    def clear_chat(self):
        self.cleared += 1


def test_play_reports_moves_and_reseats_on_server_move():
    s = FakeSession()
    p = play.Play(s)
    f = p.tick(0.02, 0.0)
    assert f.controlled and f.own_index == 1 and f.mode == MODE_THIRD and f.avatar_visible
    p.input.set_move(forward=1.0)
    for k in range(20):
        p.tick(0.02, 0.02 * (k + 1))
    assert s.reports and s.reports[-1][0][1] > 0
    s.server_move((500.0, 500.0, 5.0))                          # the server moved us
    p.input.set_move(forward=0.0)
    p.tick(0.02, 1.0)
    assert p.controller.position[:2] == (500.0, 500.0)


def test_play_camera_control_object_is_not_drawn_and_chat_sends_once():
    s = FakeSession(control_class="Camera")
    p = play.Play(s)
    f = p.tick(0.02, 0.0)
    assert f.controlled and not f.avatar_visible and f.mode == MODE_FREE
    p.open_chat()
    p.input.chat.insert("  hello\nworld  ")
    assert p.tick(0.02, 0.1).entry_line == ">   hello world  _"
    assert p.submit_chat(0.2) == "hello world"
    assert s.said == ["hello world"] and p.log.visible(0.2) == ["me: hello world"]
    p.tick(0.02, 0.3)
    assert s.cleared == 0
    p.tick(0.02, 0.2 + chat.BUBBLE_S + 0.1)
    assert s.cleared == 1                                         # the bubble times out once
    p.tick(0.02, 0.2 + chat.BUBBLE_S + 0.2)
    assert s.cleared == 1


def test_play_without_control_object_returns_an_uncontrolled_frame():
    s = FakeSession()
    s.world.control_object = None
    s.world.objects = {7: SimpleNamespace(class_name="GameObject", position=(1.0, 2.0, 3.0), angle=0.0, index=7,
                                          chat="", nickname="", name="x", motion_target=lambda: (1.0, 2.0, 3.0),
                                          jumps=False)}
    f = play.Play(s).tick(0.02, 0.0)
    assert not f.controlled and 7 in f.poses


# -- review fixes (milestone 5a) -------------------------------------------------------------------------------------

def test_camera_control_object_starts_where_it_was_placed_and_reports_nothing():
    c = Controller(controls.scale_for_height(1.8), (10.0, 20.0, 30.0))
    pose = c.update(0.016, InputState(), None, own_is_camera=True)
    assert pose.position == (10.0, 20.0, 30.0) and pose.eye == (10.0, 20.0, 30.0) and not pose.moved
    assert c.mode == MODE_FREE


@pytest.mark.parametrize("mode", [MODE_FIRST, MODE_THIRD, MODE_FREE])
def test_server_teleport_of_the_own_camera_wins_in_every_mode(mode):
    c = Controller(controls.scale_for_height(1.8), (10.0, 20.0, 30.0))
    c.mode = mode                                                # whatever the controller was doing before
    inp = InputState()
    inp.set_move(forward=1.0)
    run(c, inp, 0.2, None, own_is_camera=True)
    c.place((100.0, 100.0, 100.0), camera=True)
    idle = run(c, InputState(), 0.1, None, own_is_camera=True)
    assert idle.position == (100.0, 100.0, 100.0) and not idle.moved


@pytest.mark.parametrize("mode", [MODE_FIRST, MODE_THIRD, MODE_FREE])
def test_server_teleport_of_the_own_game_object_wins_in_every_mode(mode):
    c = Controller(controls.scale_for_height(1.8), (10.0, 20.0, 30.0))
    c.set_mode(mode)
    inp = InputState()
    inp.set_move(forward=1.0)
    run(c, inp, 0.2, None)
    c.place((100.0, 100.0, 100.0))
    pose = run(c, InputState(), 0.1, None)
    assert pose.position == (100.0, 100.0, 100.0) and not pose.moved


def test_play_does_not_send_the_old_position_after_a_server_move():
    for cls in ("Camera", "GameObject"):
        s = FakeSession(control_class=cls)
        p = play.Play(s)
        p.tick(0.02, 0.0)
        p.input.set_move(forward=1.0)
        for k in range(10):
            p.tick(0.02, 0.1 * (k + 1))
        p.input.set_move(forward=0.0)
        n = len(s.reports)
        s.server_move((500.0, 500.0, 5.0))                       # the server moved us
        for k in range(5):
            p.tick(0.02, 2.0 + 0.1 * k)
        assert len(s.reports) == n, cls
        assert p.controller.position[:2] == (500.0, 500.0), cls


def test_stopped_object_converges_on_its_last_server_position():
    m = motion.MotionTracker()
    t = 0.0
    for k in range(10):
        t = k * 0.1
        m.position(1, (k * 0.5, 0.0, 0.0), 0.0, t)
    assert m.position(1, (4.5, 0.0, 0.0), 0.0, t + 5.0)[0][0] == pytest.approx(4.5)
    assert m.position(1, (4.5, 0.0, 0.0), 0.0, t + 0.5)[0][0] == pytest.approx(4.5, abs=0.01)


def _scene(n_far=0):
    objs = {i: SimpleNamespace(position=(float(i * 10), 0.0, 0.0), class_name="GameObject") for i in range(1, 6)}
    for k in range(n_far):
        objs[100 + k] = SimpleNamespace(position=(1.0e6, 0.0, 0.0), class_name="GameObject")
    objs[0] = SimpleNamespace(position=(0.0, 0.0, 0.0), class_name="GameObject")     # the own object
    return SimpleNamespace(objects=objs, terrain=None, control_index=0)


def test_scale_ignores_the_own_object_and_one_far_object():
    w = _scene()
    base = controls.world_extent(w, exclude=0)
    w.objects[0].position = (1.0e5, 0.0, 0.0)                    # the player walked far away
    assert controls.world_extent(w, exclude=0) == pytest.approx(base)
    w.objects[100] = SimpleNamespace(position=(1.0e6, 0.0, 0.0), class_name="GameObject")
    assert controls.world_extent(w, exclude=0) < 3 * base         # one outlier must not blow the scene up
    assert controls.world_extent(w, exclude=0) <= controls.MAX_EXTENT


def test_scale_latches_and_ignores_the_players_own_walk():
    w = _scene()
    latch = controls.ScaleLatch()
    first = None
    for step in range(600):
        w.objects[0].position = (step * 5.0, 0.0, 0.0)           # walking away, one refresh per step
        sc = latch.update(w, exclude=0)
        first = first or sc
    assert sc.walk_speed == pytest.approx(first.walk_speed) and sc.walk_speed < 10.0
    for k in range(40):                                          # a big change of the scene is followed
        w.objects[200 + k] = SimpleNamespace(position=(5000.0 + 100 * k, 0.0, 0.0), class_name="GameObject")
    for _ in range(10):
        sc = latch.update(w, exclude=0)
    assert sc.walk_speed > 5 * first.walk_speed


def test_walker_placed_outside_the_terrain_is_not_snapped_to_the_edge():
    t = FakeTerrain()
    far = controls.terrain_bounds(t)[2] + 500.0
    ctl = Controller(controls.scale_for_height(1.8), (far, 0.0, 77.0))
    ctl.mode = MODE_FIRST
    inp = InputState()
    inp.set_move(strafe=0.0, forward=1.0)
    ctl.yaw = 0.0
    pose = ctl.update(0.02, inp, t)
    assert pose.position[0] == far and pose.position[2] == 77.0


def test_chat_entry_zeroes_every_camera_path():
    from pyreborn3d.app import drive_free_camera

    class Cam:
        speed, speed_scale = 10.0, 1.0

        def __init__(self):
            self.calls = []

        def look(self, yaw, pitch):
            self.calls.append(("look", yaw, pitch))

        def move_free(self, f, s, v):
            self.calls.append(("move", f, s, v))

    inp = InputState()
    inp.set_move(forward=1.0, strafe=1.0, vertical=1.0, turn=1.0, look_keys=1.0)
    inp.add_look(1.0, 1.0)
    inp.chat.open()
    cam = Cam()
    assert drive_free_camera(cam, inp, 0.1) is False
    assert all(c == ("look", 0.0, 0.0) for c in cam.calls)
    inp.chat.cancel()
    assert drive_free_camera(cam, inp, 0.1) is True


def test_chatlog_full_seen_table_never_re_adds_or_floods():
    log = chat.ChatLog()
    log.observe({i: SimpleNamespace(chat="", nickname="n", name="") for i in range(4096)}, 0.0)
    assert len(log._seen) == 4096
    objs = {5000: SimpleNamespace(chat="hello", nickname="n", name="")}
    first = log.observe(objs, 1.0)
    again = sum(log.observe(objs, 1.0 + k) for k in range(1, 20))
    assert first == 1 and again == 0
    assert len(log._seen) <= 4096


def test_standing_over_a_hole_comes_to_rest_and_reports_nothing_more():
    t = FakeTerrain(holes={(128, 128), (127, 128), (128, 127), (127, 127)})
    ctl, sc = standing(t)
    x, y = world_xy(t, 128, 128)
    ctl.place((x + 1, y + 1, 10.0))
    inp = InputState()
    run(ctl, inp, 20.0, t)
    moved = [ctl.update(0.02, inp, t).moved for _ in range(500)]
    assert not any(moved)


def test_play_does_not_reseat_on_a_float32_echo_at_large_coordinates():
    import struct
    s = FakeSession()
    s.world.control_object.position = (9000.123456789, 9000.0, 5.0)
    p = play.Play(s)
    p.tick(0.02, 0.0)
    f32 = lambda v: struct.unpack("<f", struct.pack("<f", v))[0]      # noqa: E731
    s.server_move(tuple(f32(c) for c in (9000.123456789, 9000.0, 5.0)))
    p.tick(0.02, 0.1)
    assert p.corrections == 0                                    # the echo of our own float32 position
    s.server_move((9100.0, 9000.0, 5.0))                         # a real server move still re-seats
    p.tick(0.02, 0.2)
    assert p.corrections == 1 and p.controller.position[:2] == (9100.0, 9000.0)


def test_play_does_not_resend_an_identical_position():
    s = FakeSession()
    p = play.Play(s)
    p.tick(0.02, 0.0)
    p.input.set_move(forward=1.0)
    for k in range(10):
        p.tick(0.02, 0.1 + 0.001 * k)                            # ten ticks inside one link tick
    assert len(s.reports) <= 2
    p.input.set_move(forward=0.0)
    for k in range(20):
        p.tick(0.02, 1.0 + 0.1 * k)
    n = len(s.reports)
    for k in range(20):
        p.tick(0.02, 5.0 + 0.1 * k)
    assert len(s.reports) == n


def test_pure_modules_import_no_graphics_or_numpy():
    code = ("import sys, pyreborn3d, pyreborn3d.controls, pyreborn3d.chat, pyreborn3d.motion, pyreborn3d.demo, "
            "pyreborn3d.play\n"
            "bad = [m for m in ('numpy', 'pygame', 'moderngl', 'glfw', 'OpenGL') if m in sys.modules]\n"
            "print(bad)\nsys.exit(1 if bad else 0)\n")
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stdout + r.stderr


def _camera(s, position, mode, index=5):
    s.world.objects[index] = SimpleNamespace(index=index, class_name="Camera", position=position, camera_mode=mode,
                                             follow_ghost=-1, motion_target=lambda: position, jumps=False)
    s.world.camera_index = index


def test_server_camera_mode_one_looks_at_the_own_object():
    s = FakeSession()
    _camera(s, (0.0, -10.0, 5.0), mode=1)                 # ten south of the player at the same height
    f = play.Play(s).tick(0.02, 0.0)
    assert f.mode == play.MODE_SERVER_LOOK and f.eye == (0.0, -10.0, 5.0) and f.avatar_visible
    assert f.yaw == pytest.approx(0.0) and f.pitch == pytest.approx(0.0)         # north, level
    _camera(s, (-10.0, 0.0, 15.0), mode=1)                # west and above: looks east and down
    f = play.Play(s).tick(0.02, 0.0)
    assert f.yaw == pytest.approx(math.pi / 2) and f.pitch == pytest.approx(-math.atan2(10.0, 10.0))


@pytest.mark.parametrize("mode, follow_class, position", [
    (0, "GameObject", (0.0, -10.0, 5.0)),                  # mode 0 changes nothing
    (1, "Camera", (0.0, -10.0, 5.0)),                      # a Camera that is itself the control object
    (1, "GameObject", (float("nan"), 0.0, 0.0)),           # unusable position
    (1, "GameObject", (0.0, 0.0, 5.0)),                    # on the object: nothing to turn to
])
def test_server_camera_leaves_the_view_alone_outside_mode_one(mode, follow_class, position):
    s = FakeSession(control_class=follow_class)
    _camera(s, position, mode=mode)
    f = play.Play(s).tick(0.02, 0.0)
    assert f.mode != play.MODE_SERVER_LOOK


def test_a_non_camera_ghost_named_as_camera_is_ignored():
    s = FakeSession()
    _camera(s, (0.0, -10.0, 5.0), mode=1)
    s.world.objects[5].class_name, s.world.objects[5].angle = "GameObject", 0.0
    assert play.Play(s).tick(0.02, 0.0).mode != play.MODE_SERVER_LOOK


def test_demo_stats_count_distinct_positions_and_script_time():
    st = demo.DemoStats()
    assert st.summary() == "no frames"
    for i, (pos, sec) in enumerate([((0.0, 0.0, 0.0), 0.002), ((0.0, 0.0, 0.0), 0.004), ((1.0, 0.0, 0.0), 0.010)]):
        st.frame(10.0 + i, sec, pos, pos)
    text = st.summary()
    assert "3 frames over 2.0 s" in text and "median 4.00 max 10.00" in text and "placed 2 (1.0/s)" in text


def test_demo_stats_walking_rate_leaves_out_standstill():
    st = demo.DemoStats()
    t = 100.0
    for i in range(60):                                    # one second of standstill, then three of walking
        st.frame(t + i / 60.0, 0.001, (0.0, 0.0, 0.0), (0.0, 0.0, 0.0))
    for i in range(180):
        pos = (0.0, 0.02 * i, 0.0)
        st.frame(t + 1.0 + i / 60.0, 0.002, pos, pos)
    seconds, rate = st.walking()
    assert seconds == 3 and rate == pytest.approx(60.0, abs=1.0)
    assert "walking 3 s at 6" in st.summary() and "fps)" in st.summary()


def test_gui_click_demo_stands_still_and_clicks_once():
    d = demo.DemoScript("gui-click", 10.0)
    inp = InputState()
    inp.set_move(forward=1.0)
    assert d.drive(inp, 1.0) is None and inp.drive().forward == 0.0
    assert not d.through_scripts and not d.click_due(2.0) and d.click_due(6.0) and not d.click_due(7.0)
    assert not demo.DemoScript("walk", 10.0).click_due(9.0)


def test_first_button_is_found_in_the_first_visible_root():
    pytest.importorskip("pygame")
    from pyreborn3d.app import first_button_centre
    from pyreborn.game.gs2_gui.basic_controls import GuiButtonBaseCtrl

    class Box:
        def __init__(self, children=(), visible=True):
            self.children, self.visible = list(children), visible

    class Button(GuiButtonBaseCtrl):
        def __init__(self):                       # a bare control: only rect() and visible are read
            self.visible = True
            self.children = []

        def rect(self):
            import pygame
            return pygame.Rect(100, 50, 40, 20)

    hidden = Box([Button()], visible=False)
    gui = SimpleNamespace(roots=[hidden, Box([Box(), Box([Button()])])])
    assert first_button_centre(gui) == (120, 60)
    assert first_button_centre(SimpleNamespace(roots=[hidden])) is None
    assert first_button_centre(SimpleNamespace(roots=[])) is None
