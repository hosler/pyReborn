"""Third-person orbit camera, facing, follow smoothing, figure and demo of the 3D client: pure logic."""
from __future__ import annotations

import math

import pytest

from pyreborn3d import controls, demo, figure, play
from pyreborn3d.controls import InputState, MODE_FIRST, MODE_FREE, MODE_THIRD, sample_terrain
from .test_pyreborn3d_play import FakeSession, FakeTerrain, standing, world_xy


def _third(terrain=None):
    t = terrain or FakeTerrain()
    ctl, sc = standing(t, mode=MODE_THIRD)
    return ctl, sc, t


def _angle_gap(a, b):
    return abs((a - b + math.pi) % math.tau - math.pi)


def test_default_third_person_looks_about_twenty_degrees_down_from_four_to_five_heights():
    ctl, sc, t = _third()
    pose = ctl.update(0.0, InputState(), t)
    assert math.degrees(pose.eye_pitch) == pytest.approx(-20.0, abs=1.0)
    assert 4.0 <= ctl.cam_heights <= 5.0
    assert math.dist(pose.eye, (ctl.position[0], ctl.position[1], ctl.position[2] + sc.eye_height)) == \
        pytest.approx(ctl.cam_heights * sc.height, rel=0.02)


def test_orbiting_the_camera_does_not_turn_or_move_the_character():
    ctl, sc, t = _third()
    start = ctl.update(0.0, InputState(), t)
    inp = InputState()
    inp.set_move(turn=1.0)
    inp.add_look(0.5, -0.1)
    moved = []
    for _ in range(50):
        pose = ctl.update(0.02, inp, t)
        moved.append(pose.moved)
    assert pose.yaw == start.yaw and pose.position == start.position and not any(moved)
    assert _angle_gap(pose.eye_yaw, start.eye_yaw) > 0.5


def test_moving_turns_the_character_toward_the_camera_relative_direction_at_a_bounded_rate():
    ctl, sc, t = _third()
    ctl.yaw = ctl.facing = 0.0
    inp = InputState()
    inp.set_move(strafe=1.0)                     # camera yaw 0: D walks toward +x, so the character turns to pi/2
    first = ctl.update(0.02, inp, t)
    assert 0.0 < first.yaw <= controls.FACING_TURN_RATE * 0.02 + 1e-9 and first.moved
    for _ in range(100):
        pose = ctl.update(0.02, inp, t)
    assert pose.yaw == pytest.approx(math.pi / 2, abs=1e-6)
    inp.set_move(strafe=0.0, forward=-1.0)       # S: toward the camera, a half turn the short way
    prev = pose.yaw
    for _ in range(100):
        pose = ctl.update(0.02, inp, t)
        assert _angle_gap(pose.yaw, prev) <= controls.FACING_TURN_RATE * 0.02 + 1e-9
        prev = pose.yaw
    assert _angle_gap(pose.yaw, math.pi) < 1e-6


def test_facing_takes_the_short_way_across_the_wrap():
    ctl, sc, t = _third()
    ctl.yaw = 0.0
    ctl.facing = math.tau - 0.1
    inp = InputState()
    inp.set_move(forward=1.0)                    # target 0.0: 0.1 rad away through the wrap
    pose = ctl.update(0.02, inp, t)
    assert pose.yaw < 0.05 or pose.yaw > math.tau - 0.1 + 1e-9


def test_follow_smoothing_lags_then_converges_and_is_frame_rate_independent():
    ctl, sc, t = _third()
    ctl.update(0.0, InputState(), t)
    inp = InputState()
    inp.set_move(forward=1.0)
    for _ in range(10):
        pose = ctl.update(0.02, inp, t)
    ideal = ctl.eye_for(MODE_THIRD, t, smoothed=False)
    assert math.dist(pose.eye, ideal) > 0.2 * sc.height          # the character is off-centre while starting
    inp.set_move(forward=0.0)
    for _ in range(150):
        pose = ctl.update(0.02, inp, t)
    assert math.dist(pose.eye, ctl.eye_for(MODE_THIRD, t, smoothed=False)) < 1e-3 * sc.height

    def after(dt, n):
        c, _, tt = _third()
        c.update(0.0, InputState(), tt)
        i = InputState()
        i.set_move(forward=1.0)
        for _ in range(n):
            p = c.update(dt, i, tt)
        return p.eye
    a, b = after(0.02, 20), after(0.01, 40)
    assert math.dist(a, b) < 0.1 * sc.height


def test_camera_snaps_on_a_teleport_and_when_far_behind():
    ctl, sc, t = _third()
    ctl.update(0.0, InputState(), t)
    x, y = world_xy(t, 200, 200)
    ctl.place((x, y, 10.0))
    pose = ctl.update(0.02, InputState(), t)
    assert math.dist(pose.eye, ctl.eye_for(MODE_THIRD, t, smoothed=False)) < 1e-6
    ctl.position = (x + 1000.0 * sc.height, y, 10.0)             # moved without place(): far behind
    pose = ctl.update(0.02, InputState(), t)
    assert math.dist(pose.eye, ctl.eye_for(MODE_THIRD, t, smoothed=False)) < 1e-6


def test_camera_stays_above_terrain_and_is_pulled_in_by_a_hill_behind():
    hill = FakeTerrain(fn=lambda sx, sy: 10.0 + (80.0 if sy < 128 else 0.0))   # a wall rising right behind the walker
    ctl, sc = standing(hill, sy=128, mode=MODE_THIRD)
    ctl.position = (ctl.position[0], ctl.position[1], 10.0)
    pose = ctl.update(0.0, InputState(), hill)
    head = (ctl.position[0], ctl.position[1], 10.0 + sc.eye_height)
    assert math.dist(pose.eye[:2], head[:2]) < 0.5 * ctl.cam_heights * sc.height    # pulled in, not behind the wall
    ground = sample_terrain(hill, pose.eye[0], pose.eye[1]).height
    assert pose.eye[2] >= ground + sc.chase_clearance - 1e-9
    # and no sampled point of the line from the head to the eye is below the ground
    for k in range(1, 11):
        p = tuple(h + (e - h) * k / 10 for h, e in zip(head, pose.eye))
        g = sample_terrain(hill, p[0], p[1]).height
        assert g is None or p[2] >= g - 1e-6


def test_zoom_is_bounded_and_ignores_non_finite():
    ctl, sc, t = _third()
    ctl.zoom(1e9)
    assert ctl.cam_heights == controls.CAM_MAX_HEIGHTS
    ctl.zoom(-1e9)
    assert ctl.cam_heights == controls.CAM_MIN_HEIGHTS
    before = ctl.cam_heights
    for bad in (math.nan, math.inf, -math.inf, "x", None):
        ctl.zoom(bad)
    assert ctl.cam_heights == before
    inp = InputState()
    inp.add_zoom(3.0)
    inp.add_zoom(math.nan)
    ctl.update(0.02, inp, t)
    assert ctl.cam_heights > before


def test_third_person_pitch_is_clamped():
    ctl, sc, t = _third()
    inp = InputState()
    inp.add_look(0.0, 5.0)
    assert ctl.update(0.02, inp, t).eye_pitch == pytest.approx(controls.THIRD_PITCH_MAX)
    inp.add_look(0.0, -9.0)
    assert ctl.update(0.02, inp, t).eye_pitch == pytest.approx(controls.THIRD_PITCH_MIN)


def test_non_finite_input_leaves_the_third_person_view_finite():
    ctl, sc, t = _third()
    inp = InputState()
    inp.add_look(math.nan, math.inf)
    inp.set_move(forward=math.nan, turn=math.inf)
    for dt in (math.nan, 0.02, math.inf):
        pose = ctl.update(dt, inp, t)
        assert all(math.isfinite(c) for c in pose.eye) and math.isfinite(pose.yaw)


def test_first_person_mouse_turns_the_character_directly():
    ctl, sc = standing(FakeTerrain(), mode=MODE_FIRST)
    inp = InputState()
    inp.add_look(0.7, 0.0)
    pose = ctl.update(0.02, inp, FakeTerrain())
    assert pose.yaw == pytest.approx(0.7) and pose.eye_yaw == pytest.approx(0.7) and pose.moved


def test_free_camera_flight_does_not_turn_the_character():
    ctl, sc, t = _third()
    ctl.set_mode(MODE_FREE)
    face = ctl.facing
    inp = InputState()
    inp.set_move(turn=1.0, forward=1.0)
    for _ in range(20):
        pose = ctl.update(0.02, inp, t)
    assert pose.yaw == face and not pose.moved


def test_play_reports_the_characters_facing_not_the_camera_heading():
    s = FakeSession()
    p = play.Play(s)
    p.tick(0.02, 0.0)
    p.input.set_move(turn=1.0)
    for k in range(20):
        p.tick(0.02, 0.1 * (k + 1))
    assert s.reports == []                       # orbiting sends nothing
    p.input.set_move(turn=0.0, strafe=1.0)
    for k in range(40):
        p.tick(0.02, 3.0 + 0.1 * k)
    assert s.reports
    pos, yaw = s.reports[-1]
    assert yaw == pytest.approx(p.controller.facing)


def test_figure_is_one_height_tall_with_a_front_marker():
    parts = figure.figure_parts(1.8)
    top = max(p.center[2] + p.size[2] / 2 for p in parts)
    bottom = min(p.center[2] - p.size[2] / 2 for p in parts)
    assert bottom == pytest.approx(0.0, abs=1e-9) and top == pytest.approx(1.8, rel=0.1)
    markers = [p for p in parts if p.role == "marker"]
    assert markers and all(m.center[1] > 0 for m in markers)
    assert {p.role for p in parts} >= {"legs", "body", "skin", "marker"}


def test_walk_demo_orbits_the_camera_and_changes_direction():
    d = demo.DemoScript("walk", 8.0)
    inp = InputState()
    seen = []
    for k in range(80):
        d.drive(inp, k * 0.1)
        seen.append((round(inp.forward, 2), round(inp.strafe, 2), round(inp.turn, 2)))
    assert any(f == 0.0 and s == 0.0 and tr != 0.0 for f, s, tr in seen)      # a stand-still orbit
    assert len({(f, s) for f, s, _ in seen}) >= 3                              # and several directions


def test_key_hints_match_the_scheme():
    from pyreborn3d.app import KEY_HINTS
    assert "orbit" in KEY_HINTS["third"] and "zoom" in KEY_HINTS["third"]
    assert "turn" in KEY_HINTS["first"] and "fly" in KEY_HINTS["free"]
