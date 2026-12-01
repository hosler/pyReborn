"""Movement type and movement data (GameObject sections 6 and 7) as the glide target of other objects.

Sources: lab note third-party/Graal_analysis/torque/3d-movetype-rigid-list-512-2026-11-26.md (rigid and interpolate
glide toward the movement data's position while the transform stays put; list jumps) and the C++ rebuild's
render/motion.cpp (the target is the movement position; list jumps)."""
from __future__ import annotations

import math

from reborn_protocol.link3d.objects import GameObjectState, MovementData

from pyreborn3d import motion
from pyreborn3d.motion import MotionTracker
from pyreborn3d.world import WorldObject


def state(pos=(0.0, 0.0, 0.0), kind="", move=None, has_data=True):
    s = GameObjectState()
    s.position = pos
    s.movetype = kind
    s.has_movement = kind in ("interpolate", "list", "rigid")
    if move is not None and s.has_movement:
        s.movement = MovementData(position=move)
        s.has_movement_data = has_data
    return s


def drive(obj, tracker, times):
    """Draw obj at each time; returns the drawn positions."""
    return [tracker.position(1, obj.motion_target(), obj.angle, t, obj.jumps)[0] for t in times]


def test_rigid_glides_to_the_movement_position_while_the_transform_stays():
    obj, tr = WorldObject(1, "GameObject"), MotionTracker()
    obj.load(state((10.0, 0.0, 0.0), "rigid", (10.0, 0.0, 0.0)))
    drive(obj, tr, [0.0])
    obj.load(state((10.0, 0.0, 0.0), "rigid", (12.0, 0.0, 0.0)))       # only section 7 changed
    assert obj.motion_target() == (12.0, 0.0, 0.0) and not obj.jumps
    start, a, b, c = drive(obj, tr, [1.0, 1.25, 1.5, 3.0])             # the update is seen at t = 1.0
    assert start[0] == 10.0 and 10.0 < a[0] < b[0] < 12.0 + 1e-9        # on the way, not a jump
    assert c[0] <= 12.0 + 0.5


def test_interpolate_behaves_like_rigid():
    obj, tr = WorldObject(1, "GameObject"), MotionTracker()
    obj.load(state((0.0, 0.0, 0.0), "interpolate", (0.0, 0.0, 0.0)))
    drive(obj, tr, [0.0])
    obj.load(state((0.0, 0.0, 0.0), "interpolate", (0.0, 4.0, 0.0)))
    mid = drive(obj, tr, [1.0, 1.5])[1]
    assert 0.0 < mid[1] < 4.0 and obj.motion_target() == (0.0, 4.0, 0.0)


def test_list_jumps_onto_each_target_and_never_extrapolates():
    obj, tr = WorldObject(1, "GameObject"), MotionTracker()
    obj.load(state((0.0, 0.0, 0.0), "list", (0.0, 0.0, 0.0)))
    drive(obj, tr, [0.0])
    obj.load(state((0.0, 0.0, 0.0), "list", (40.0, 0.0, 0.0)))
    assert obj.jumps
    assert drive(obj, tr, [0.01, 0.2, 5.0]) == [(40.0, 0.0, 0.0)] * 3        # lands at once, then stays


def test_list_position_comes_from_the_last_entry():
    entries = ((0,) * 8, (0x41200000, 0x41A00000, 0x00000000) + (0,) * 5)         # f32 10.0, 20.0, 0.0
    s = state((0.0, 0.0, 0.0), "list", (10.0, 20.0, 0.0))
    s.movement = MovementData(position=(10.0, 20.0, 0.0), entries=entries)
    obj = WorldObject(1, "GameObject")
    obj.load(s)
    assert obj.motion_target() == (10.0, 20.0, 0.0)


def test_no_movetype_keeps_the_transform_glide():
    obj, tr = WorldObject(1, "GameObject"), MotionTracker()
    obj.load(state((0.0, 0.0, 0.0), ""))
    drive(obj, tr, [0.0])
    obj.load(state((3.0, 0.0, 0.0), ""))
    assert obj.movetype == "" and obj.move_target is None and obj.motion_target() == (3.0, 0.0, 0.0)
    assert 0.0 < drive(obj, tr, [1.0, 1.5])[1][0] < 3.0


def test_movement_type_without_data_uses_the_transform():
    obj = WorldObject(1, "GameObject")
    obj.load(state((5.0, 1.0, 0.0), "rigid", None))
    assert obj.motion_target() == (5.0, 1.0, 0.0)


def test_the_latest_of_transform_and_movement_wins():
    obj = WorldObject(1, "GameObject")
    obj.load(state((0.0, 0.0, 0.0), "rigid", (1.0, 0.0, 0.0)))
    assert obj.motion_target() == (1.0, 0.0, 0.0)
    obj.load(state((9.0, 0.0, 0.0), "rigid", (1.0, 0.0, 0.0)))                  # only the transform moved
    assert obj.motion_target() == (9.0, 0.0, 0.0)
    obj.load(state((9.0, 0.0, 0.0), "rigid", (2.0, 0.0, 0.0)))                  # now the movement data
    assert obj.motion_target() == (2.0, 0.0, 0.0)


def test_hostile_movement_data_is_sanitised():
    obj = WorldObject(1, "GameObject")
    obj.load(state((1.0, 1.0, 1.0), "rigid", (2.0, 2.0, 2.0)))
    obj.load(state((1.0, 1.0, 1.0), "rigid", (math.nan, math.inf, 1e30)))
    t = obj.motion_target()
    assert all(math.isfinite(c) and abs(c) <= 1.0e6 for c in t)


def test_extrapolation_is_bounded_after_a_silence():
    obj, tr = WorldObject(1, "GameObject"), MotionTracker()
    obj.load(state((0.0, 0.0, 0.0), "rigid", (0.0, 0.0, 0.0)))
    drive(obj, tr, [0.0])
    for i in range(1, 6):                                       # 0.5 units every 0.1 s
        obj.load(state((0.0, 0.0, 0.0), "rigid", (0.5 * i, 0.0, 0.0)))
        drive(obj, tr, [0.1 * i, 0.1 * i + 0.09])
    last = obj.motion_target()[0]
    far = drive(obj, tr, [10.0, 60.0])
    assert all(abs(p[0] - last) < 1e-9 for p in far)             # a long silence settles on the last target
    for t in (0.5 + 0.02, 0.5 + 0.12, 0.5 + 0.2):
        assert drive(obj, tr, [t])[0][0] - last <= 0.5 + 1e-9       # never past one more step


def test_a_new_object_and_a_movetype_change_start_clean():
    obj = WorldObject(1, "GameObject")
    obj.load(state((0.0, 0.0, 0.0), "rigid", (3.0, 0.0, 0.0)))
    obj.load(state((7.0, 0.0, 0.0), ""))                                    # the server cleared the movetype
    assert obj.movetype == "" and obj.motion_target() == (7.0, 0.0, 0.0)


def test_play_glide_uses_the_motion_target():
    from types import SimpleNamespace
    from pyreborn3d.play import Play
    obj = WorldObject(7, "GameObject")
    obj.load(state((0.0, 0.0, 0.0), "list", (30.0, 0.0, 0.0)))
    world = SimpleNamespace(objects={7: obj})
    play = Play.__new__(Play)
    play.motion = MotionTracker()
    out = Play._glide(play, world, 1.0, -1)
    assert out[7][0] == (30.0, 0.0, 0.0)
