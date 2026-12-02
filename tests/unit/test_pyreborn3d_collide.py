"""The own walker against walls: server corrections, the refusal latch, obstacles from shape bounds, cliff squares
and the axis-separated slide (pyreborn3d/play.py, controls.py, collide.py)."""
import math
from types import SimpleNamespace

import pytest

from pyreborn3d import collide, controls, play
from pyreborn3d.collide import Obstacles, cliff_under, slide
from pyreborn3d.controls import Controller, InputState, MODE_THIRD

from .test_pyreborn3d_play import FakeSession, FakeTerrain, world_xy

HALF = collide.BODY_HALF_HEIGHTS * controls.PERSON_HEIGHT_M        # 1.0: the 2D player's box, half side
BOX = ((-1.0, -1.0, 0.0), (1.0, 1.0, 2.0))


def flat_session():
    """A session on flat metre terrain (a person-sized walker) standing at the origin."""
    t = FakeTerrain(fn=lambda sx, sy: 0.0, square=1)
    s = FakeSession(terrain=t)
    s.world.control_object.position = (0.0, 0.0, 0.0)
    s.world.control_object.shape = "figure.3ds"
    return s


def obj(index, position, shape="box.3ds", flags=0x48, name="Thing", movetype="", scale=(0.0, 0.0, 0.0)):
    return SimpleNamespace(index=index, class_name="GameObject", name=name, shape=shape, position=position,
                           axis=(0.0, 0.0, 1.0), angle=0.0, scale=scale, flags=flags, movetype=movetype)


def walk(p, seconds, t0, dt=0.02, log=None):
    t = t0
    for _ in range(int(round(seconds / dt))):
        t = round(t + dt, 6)
        p.tick(dt, t)
        if log is not None:
            log.append((t, p.controller.position))
    return t


# -- a correction is taken at once, keys held, and the walker stays at the wall -----------------------------------

def test_a_correction_is_taken_at_once_while_the_key_is_held_and_nothing_snaps_on_release():
    s = flat_session()
    p = play.Play(s)
    p.tick(0.02, 0.0)
    p.input.set_move(forward=1.0)
    t = walk(p, 0.6, 0.0)
    ahead = p.controller.position
    wall = (ahead[0], ahead[1] - 0.5, ahead[2])                  # the server stopped us half a metre back
    s.server_move(wall)
    t = walk(p, 0.02, t)
    assert p.corrections == 1 and p.controller.position[1] == pytest.approx(wall[1])
    n = len(s.reports)
    log = []
    t = walk(p, 1.0, t, log=log)                                 # still holding forward: no pushing in, no stutter
    assert max(pos[1] for _, pos in log) <= wall[1] + 1e-9
    assert all(r[0][1] <= wall[1] + 1e-9 for r in s.reports[n:])
    p.input.set_move(forward=0.0)
    walk(p, 0.5, t)
    assert p.controller.position[1] == pytest.approx(wall[1]) and p.corrections == 1


def test_late_states_that_agree_with_our_reports_never_pull_the_walker_back():
    """A server that relays the own object back, 200 ms late: ordinary latency is no correction."""
    s = flat_session()
    p = play.Play(s)
    p.tick(0.02, 0.0)
    p.input.set_move(forward=1.0)
    sent_at = []                                                 # (time, position) as the session sent them
    real = s.set_own_transform

    def record(position, yaw):
        sent_at.append((p.last_now, position))
        real(position, yaw)
    s.set_own_transform = record
    t, ys, next_state = 0.0, [], 0.05
    for _ in range(150):                                         # 3 s of walking
        t = round(t + 0.02, 6)
        if t >= next_state:
            next_state += 0.05
            late = [pos for at, pos in sent_at if at <= t - 0.2]
            if late:
                s.server_move(late[-1])
        p.tick(0.02, t)
        ys.append(p.controller.position[1])
    assert p.corrections == 0 and p.agreements > 10
    assert all(b >= a for a, b in zip(ys, ys[1:]))               # never a step backwards
    p.input.set_move(forward=0.0)
    for at, pos in sent_at[-5:]:                                 # the tail arrives after we stopped
        s.server_move(pos)
        t = walk(p, 0.05, t)
    assert p.corrections == 0 and p.controller.position[1] == pytest.approx(ys[-1], abs=1e-6)


def test_a_state_near_but_not_on_a_report_is_a_correction():
    """pygserver's refused step lands 1 cm off where we stood: no report matches it, so it is taken."""
    s = flat_session()
    p = play.Play(s)
    p.tick(0.02, 0.0)
    p.input.set_move(forward=1.0)
    t = walk(p, 1.0, 0.0)
    reports = [r[0] for r in s.reports]
    s.server_move(reports[-6])                                   # an exact copy of an older report: agrees
    t = walk(p, 0.02, t)
    assert p.corrections == 0
    nudged = (reports[-6][0], reports[-6][1] - 0.01, reports[-6][2])
    p.input.set_move(forward=0.0)
    s.server_move(nudged)
    walk(p, 0.02, t)
    assert p.corrections == 1 and p.controller.position[1] == pytest.approx(nudged[1])


def test_the_refusal_latch_lets_go_when_the_input_turns():
    s = flat_session()
    p = play.Play(s)
    p.tick(0.02, 0.0)
    p.input.set_move(forward=1.0)
    t = walk(p, 0.6, 0.0)
    ahead = p.controller.position
    s.server_move((ahead[0], ahead[1] - 0.4, 0.0))
    t = walk(p, 0.3, t)
    assert p.controller.refused is not None
    y = p.controller.position[1]
    p.input.set_move(forward=0.0, strafe=1.0)                    # along the wall: free
    t = walk(p, 0.3, t)
    assert p.controller.position[0] > ahead[0] + 0.5 and p.controller.position[1] == pytest.approx(y)
    assert p.controller.refused is None


def test_pushing_diagonally_into_a_refused_wall_slides_along_it():
    s = flat_session()
    p = play.Play(s)
    p.tick(0.02, 0.0)
    p.input.set_move(forward=1.0)
    t = walk(p, 0.6, 0.0)
    ahead = p.controller.position
    s.server_move((ahead[0], ahead[1] - 0.3, 0.0))
    t = walk(p, 0.02, t)
    p.input.set_move(forward=1.0, strafe=0.4)                    # within the latch's turn: into the wall and along it
    x0, y0 = p.controller.position[:2]
    walk(p, 0.5, t)
    assert p.controller.position[0] > x0 + 0.3 and p.controller.position[1] == pytest.approx(y0)


# -- obstacles from shape bounds -----------------------------------------------------------------------------------

def placed(*objects, own_shape="figure.3ds", bounds=BOX):
    obs = Obstacles()
    obs.add_bounds("box.3ds", bounds)
    own = SimpleNamespace(index=1, class_name="GameObject", shape=own_shape, position=(0.0, 0.0, 0.0))
    world = SimpleNamespace(objects={o.index: o for o in objects}, control_index=1, control_object=own)
    world.objects[1] = own
    obs.refresh(world, (0.0, 0.0, 0.0), controls.PERSON_HEIGHT_M)
    return obs


def test_a_box_stops_the_body_flush_and_a_diagonal_push_slides():
    obs = placed(obj(5, (0.0, 5.0, 0.0)))                        # footprint x -1..1, y 4..6
    assert obs.blocked(0.0, 3.5) and not obs.blocked(0.0, 3.0) and not obs.blocked(2.0, 5.0)
    x, y = obs.slide((0.0, 0.0), (0.0, 10.0))
    assert x == 0.0 and 3.0 - 0.01 <= y <= 3.0
    x, y = obs.slide((-0.5, 0.0), (0.5, 4.0))                    # diagonal: the x part goes, y stops at the box
    assert x == 0.5 and 3.0 - 0.01 <= y <= 3.0
    assert obs.slide((0.0, 0.0), (0.0, 2.0)) == (0.0, 2.0)       # a free step is exact


def test_the_slide_never_cuts_the_corner_between_two_diagonal_boxes():
    obs = placed(obj(5, (2.0, 0.0, 0.0)), obj(6, (0.0, 2.0, 0.0)))
    start = (-1.0, -1.0)
    assert not obs.blocked(*start)
    end = obs.slide(start, (3.0, 3.0))
    assert not obs.blocked(*end)
    assert not (end[0] > 0.0 and end[1] > 0.0)                   # it did not get past the corner


def test_a_body_inside_an_obstacle_is_let_out():
    obs = placed(obj(5, (0.0, 0.0, 0.0)))
    assert obs.blocked(0.0, 0.5)
    assert obs.slide((0.0, 0.5), (0.0, 4.0)) == (0.0, 4.0)


def test_what_is_not_an_obstacle():
    obs = placed(obj(5, (0.0, 3.0, 0.0), flags=0x08),            # no collision flag
                 obj(6, (3.0, 0.0, 0.0), name="Player_bob"),     # a relayed player
                 obj(7, (-3.0, 0.0, 0.0), movetype="interpolate"),
                 obj(8, (0.0, -3.0, 0.0), shape="figure.3ds"),   # wears the own object's shape
                 obj(9, (6.0, 6.0, 0.0), shape="missing.3ds"))   # not loaded yet
    for x, y in ((0.0, 3.0), (3.0, 0.0), (-3.0, 0.0), (0.0, -3.0), (6.0, 6.0)):
        assert not obs.blocked(x, y)
    assert "missing.3ds" in obs.missing
    flat = placed(obj(5, (0.0, 3.0, 0.0)), bounds=((-1.0, -1.0, 0.0), (1.0, 1.0, 0.1)))   # a door pad
    high = placed(obj(5, (0.0, 3.0, 0.0)), bounds=((-1.0, -1.0, 2.5), (1.0, 1.0, 4.0)))   # overhead
    assert not flat.blocked(0.0, 3.0) and not high.blocked(0.0, 3.0)


def test_a_rotated_object_blocks_by_its_turned_footprint():
    long_wall = ((-4.0, -0.25, 0.0), (4.0, 0.25, 1.0))
    o = obj(5, (0.0, 0.0, 0.0))
    o.angle = math.pi / 2                                        # a quarter turn: the wall runs along y
    obs = placed(o, bounds=long_wall)
    assert obs.blocked(0.0, 3.5) and not obs.blocked(3.5, 0.0)


def test_shapes_wanted_and_added_later_start_blocking():
    asked = []
    obs = Obstacles(want=asked.append)
    own = SimpleNamespace(index=1, class_name="GameObject", shape="figure.3ds", position=(0.0, 0.0, 0.0))
    world = SimpleNamespace(objects={1: own, 5: obj(5, (0.0, 5.0, 0.0))}, control_index=1, control_object=own)
    obs.refresh(world, (0.0, 0.0, 0.0), 1.8)
    assert asked == ["box.3ds"] and not obs.blocked(0.0, 4.5)
    obs.add_bounds("box.3ds", BOX)
    obs.refresh(world, (0.0, 0.0, 0.0), 1.8)
    assert obs.blocked(0.0, 4.5)
    obs.add_shape("box.3ds", SimpleNamespace(bounds_min=(-1.0, -1.0, 0.0), bounds_max=(1.0, 1.0, float("nan"))))
    obs.refresh(world, (0.0, 0.0, 0.0), 1.8)
    assert not obs.blocked(0.0, 4.5)                             # an unusable box blocks nothing


# -- terrain: cliff squares ------------------------------------------------------------------------------------------

def test_a_cliff_square_blocks_and_a_shore_does_not():
    rock = FakeTerrain(fn=lambda sx, sy: 2.5 if sx >= 131 else 0.0, square=1)      # the ramp is square 130
    shore = FakeTerrain(fn=lambda sx, sy: 0.0 if sx >= 131 else -1.0, square=1)    # one metre over a square
    x, y = world_xy(rock, 129, 128)
    assert not cliff_under(rock, x - 0.5, y + 0.5, HALF)  # body over squares 127..129
    assert cliff_under(rock, x + 0.5, y + 0.5, HALF)      # body reaches into square 130
    assert not cliff_under(rock, x, y + 0.5, HALF)        # flush against it is free
    assert not cliff_under(shore, x + 0.5, y + 0.5, HALF)
    assert not cliff_under(FakeTerrain(square=1, chunks={}), x, y, HALF)       # nothing arrived yet


def test_the_walker_stops_at_a_cliff_and_slides_along_it():
    rock = FakeTerrain(fn=lambda sx, sy: 2.5 if sy >= 131 else 0.0, square=1)
    sc = controls.scale_for_height(controls.PERSON_HEIGHT_M)
    x, y = world_xy(rock, 128, 128)
    ctl = Controller(sc, (x + 0.5, y + 0.5, 0.0))
    ctl.grounded = True
    inp = InputState()
    inp.set_move(forward=1.0, strafe=0.5)
    for _ in range(100):
        ctl.update(0.02, inp, rock)
    edge = world_xy(rock, 0, 130)[1]                            # the ramp square's south edge
    assert ctl.position[1] == pytest.approx(edge - HALF, abs=0.01)
    assert ctl.position[0] > x + 2.0                             # slid along it


def test_the_walker_stops_flush_against_an_obstacle():
    sc = controls.scale_for_height(controls.PERSON_HEIGHT_M)
    ctl = Controller(sc, (0.0, 0.0, 0.0))
    ctl.obstacles = placed(obj(5, (0.0, 5.0, 0.0)))
    inp = InputState()
    inp.set_move(forward=1.0)
    for _ in range(100):
        ctl.update(0.02, inp, None)
    assert ctl.position[1] == pytest.approx(3.0, abs=0.01) and ctl.mode == MODE_THIRD


def test_the_axis_separated_slide_goes_x_first():
    wall_y = lambda x, y: y < 1.0                                # noqa: E731
    assert slide((0.0, 0.0), (2.0, 2.0), wall_y, 0.5) == pytest.approx((2.0, 1.0), abs=0.01)
    assert slide((0.0, 0.0), (0.0, 0.0), wall_y, 0.5) == (0.0, 0.0)


# -- the session records what the server says about the own object ------------------------------------------------

def test_the_session_keeps_the_servers_own_object_states():
    from reborn_protocol.link3d import ControlObject, GhostCreated, GhostUpdated
    from reborn_protocol.link3d.objects import GameObjectState
    from pyreborn3d.session import Session3D
    s = Session3D("127.0.0.1", 1, udp_only=True)
    events = [GhostCreated(1, 4, "GameObject", GameObjectState(position=(1.0, 2.0, 3.0))),
              ControlObject(1, 0, "GameObject"),
              GhostUpdated(1, 4, "GameObject", GameObjectState(position=(4.0, 5.0, 6.0))),
              GhostCreated(2, 4, "GameObject", GameObjectState(position=(7.0, 8.0, 9.0)))]
    s.transport = SimpleNamespace(step=lambda now=None: None)
    s.link = SimpleNamespace(drain_events=lambda: list(events))
    s.step()
    assert s.take_own_states() == [(4.0, 5.0, 6.0)] and s.take_own_states() == []


def test_a_long_server_move_is_a_move_not_a_wall():
    s = flat_session()
    p = play.Play(s)
    p.tick(0.02, 0.0)
    p.input.set_move(forward=1.0)
    t = walk(p, 0.3, 0.0)
    s.server_move((20.0, 30.0, 0.0))                             # a teleport: no direction to keep out of
    t = walk(p, 0.02, t)
    assert p.corrections == 1 and p.controller.refused is None
    y = p.controller.position[1]
    walk(p, 0.3, t)
    assert p.controller.position[1] > y + 1.0                    # still walking where the key says


# -- prediction modes: the default moves like the 5.12 client until the server refuses a step ------------------------

def hill(grade, foot=124, square=8):
    """Flat ground, then a hill of ``grade`` (rise per metre) from square column ``foot`` east."""
    return FakeTerrain(fn=lambda sx, sy: grade * square * max(0, sx - foot), square=square)


def world_obj(index, position, shape="box.3ds"):
    from pyreborn3d.world import WorldObject
    return WorldObject(index, "GameObject", name="Thing", shape=shape, position=position, flags=0x48)


def walk_east(collision, terrain, objects=(), seconds=10.0, obstacles=None):
    s = FakeSession(terrain=terrain)
    x, y = world_xy(terrain, 120, 128)
    s.world.control_object.position = (x + 4.0, y + 4.0, 0.0)
    s.world.control_object.shape = "figure.3ds"
    for o in objects:
        s.world.objects[o.index] = o
    p = play.Play(s, collision=collision, obstacles=obstacles)
    p.tick(0.02, 0.0)
    p.controller.yaw = math.pi / 2                               # east
    p.input.set_move(forward=1.0)
    path = []
    t = 0.0
    for _ in range(int(seconds / 0.02)):
        t = round(t + 0.02, 6)
        p.tick(0.02, t)
        path.append(p.controller.position)
    return p, path


@pytest.mark.parametrize("degrees", [11.0, 14.0, 22.0])
def test_a_stock_hill_on_8_m_squares_is_walked_up_in_every_mode(degrees):
    grade = math.tan(math.radians(degrees))
    t = hill(grade)
    foot = world_xy(t, 124, 0)[0]
    auto, path_auto = walk_east("auto", t)
    off, path_off = walk_east("off", t)
    on, path_on = walk_east("on", t)
    assert path_auto == path_off                                 # auto with no correction: no prediction at all
    assert path_auto[-1][0] > foot + 20.0 and path_on[-1][0] > foot + 20.0
    assert path_on[-1][2] == pytest.approx(path_auto[-1][2], abs=0.5)


def test_the_slope_rule_is_per_metre_not_per_square():
    assert not cliff_under(hill(math.tan(math.radians(40.0))), *world_xy(hill(0.0), 126, 128), HALF)
    rock = FakeTerrain(fn=lambda sx, sy: 2.5 if sx >= 131 else 0.0, square=1)        # derived rock: 2.5 m in 1 m
    assert cliff_under(rock, world_xy(rock, 130, 128)[0] + 0.5, world_xy(rock, 130, 128)[1], HALF)
    assert collide.SLOPE_LIMIT == pytest.approx(1.5)


def test_shapes_with_the_collision_flag_do_not_block_until_the_server_refuses_a_step():
    t = FakeTerrain(fn=lambda sx, sy: 0.0, square=1)
    x, y = world_xy(t, 120, 128)
    wall = world_obj(5, (x + 12.0, y + 4.0, 0.0))                # a box 8 m ahead, on the path
    obs = Obstacles()
    obs.add_bounds("box.3ds", BOX)
    p, path = walk_east("auto", t, objects=[wall], seconds=3.0, obstacles=obs)
    assert path[-1][0] > x + 15.0 and not p.predicting           # walked through: the 5.12 client does
    obs2 = Obstacles()
    obs2.add_bounds("box.3ds", BOX)
    p, path = walk_east("on", t, objects=[wall], seconds=3.0, obstacles=obs2)
    assert path[-1][0] == pytest.approx(x + 12.0 - 2.0, abs=0.02)  # forced on: stops flush


def test_auto_turns_prediction_on_at_the_first_refused_step_and_keeps_it():
    t = FakeTerrain(fn=lambda sx, sy: 0.0, square=1)
    s = FakeSession(terrain=t)
    s.world.control_object.position = (0.0, 0.0, 0.0)
    s.world.control_object.shape = "figure.3ds"
    s.world.objects[5] = world_obj(5, (0.0, 12.0, 0.0))           # a box north, footprint y 11..13
    obs = Obstacles()
    obs.add_bounds("box.3ds", BOX)
    p = play.Play(s, obstacles=obs)
    p.tick(0.02, 0.0)
    assert not p.predicting and not p.controller.predict
    p.input.set_move(forward=1.0)
    t_ = walk(p, 0.5, 0.0)
    ahead = p.controller.position
    s.server_move((ahead[0], ahead[1] - 0.3, 0.0))               # the server refused a step
    t_ = walk(p, 0.02, t_)
    assert p.predicting and p.controller.predict and p.corrections == 1
    p.input.set_move(forward=0.0, strafe=1.0)                    # let go of the latch: strafe, then north again
    t_ = walk(p, 0.2, t_)
    p.input.set_move(forward=1.0, strafe=0.0)
    walk(p, 3.0, t_)
    assert p.controller.position[1] == pytest.approx(10.0, abs=0.02) and p.corrections == 1


# -- late copies come back in order and soon --------------------------------------------------------------------------

def test_a_server_move_back_to_a_spot_we_left_a_while_ago_wins():
    s = flat_session()
    p = play.Play(s)
    p.tick(0.02, 0.0)
    p.input.set_move(forward=1.0)
    t = walk(p, 2.0, 0.0)
    back = s.reports[len(s.reports) // 3][0]                      # stood there over a second ago
    p.input.set_move(forward=0.0)
    s.server_move(back)
    walk(p, 0.02, t)
    assert p.corrections == 1 and p.controller.position[1] == pytest.approx(back[1])


def test_a_late_copy_older_than_one_already_matched_is_the_servers():
    s = flat_session()
    p = play.Play(s)
    p.tick(0.02, 0.0)
    p.input.set_move(forward=1.0)
    t = walk(p, 0.6, 0.0)
    reports = [r[0] for r in s.reports]
    s.server_move(reports[-2])
    t = walk(p, 0.02, t)
    s.server_move(reports[-2])                                    # the same copy again: still agrees
    t = walk(p, 0.02, t)
    assert p.corrections == 0
    s.server_move(reports[-4])                                    # out of order: the server took moves back
    walk(p, 0.02, t)
    assert p.corrections == 1


def test_a_walker_already_inside_an_obstacle_is_not_held_by_the_prediction():
    """The server places a blocked mover (pygserver Bridge.free_spot): the client neither holds nor steers it."""
    sc = controls.scale_for_height(controls.PERSON_HEIGHT_M)
    for forward in (1.0, -1.0):
        ctl = Controller(sc, (0.0, 3.5, 0.0))                    # half a metre into a box whose contact is y = 3
        ctl.obstacles = placed(obj(5, (0.0, 5.0, 0.0)))
        inp = InputState()
        inp.set_move(forward=forward)
        ctl.update(0.02, inp, None)
        assert ctl.position[1] == pytest.approx(3.5 + forward * sc.walk_speed * 0.02)
    ctl = Controller(sc, (0.0, 3.5, 0.0))
    ctl.obstacles = placed(obj(5, (0.0, 5.0, 0.0)))
    inp = InputState()
    inp.set_move(forward=-1.0)
    for _ in range(40):                                          # out, then turn round: the box stops it again
        ctl.update(0.02, inp, None)
    inp.set_move(forward=1.0)
    for _ in range(100):
        ctl.update(0.02, inp, None)
    assert ctl.position[1] == pytest.approx(3.0, abs=0.01)


# -- a refused step versus a push, and late copies after standing still ------------------------------------------------

@pytest.mark.parametrize("push", [(2.0, 0.0), (0.0, 2.0), (-2.0, 0.0)])
def test_a_script_push_sideways_or_forwards_does_not_turn_prediction_on(push):
    s = flat_session()
    p = play.Play(s)                                             # auto
    p.tick(0.02, 0.0)
    p.input.set_move(forward=1.0)                                # walking +y
    t = walk(p, 0.5, 0.0)
    pos = p.controller.position
    s.server_move((pos[0] + push[0], pos[1] + push[1], pos[2]))
    walk(p, 0.04, t)
    assert p.corrections == 1 and not p.predicting and p.controller.refused is None


def test_a_warp_does_not_turn_prediction_on():
    s = flat_session()
    p = play.Play(s)
    p.tick(0.02, 0.0)
    p.input.set_move(forward=1.0)
    t = walk(p, 0.5, 0.0)
    s.server_move((40.0, -30.0, 0.0))
    walk(p, 0.04, t)
    assert p.corrections == 1 and not p.predicting


@pytest.mark.parametrize("one_way", [0.1, 0.2, 0.3])
def test_standing_still_then_walking_off_with_an_update_in_flight_is_no_correction(one_way):
    """Stand 1 s, walk off: an own-object update the server sent just then (a chat, a prop) carries the spot we
    stood on, which we reported a second ago but which was our newest report until we walked off."""
    s = flat_session()
    p = play.Play(s)
    p.tick(0.02, 0.0)
    inflight, last_echo, injected, t = [], None, False, 0.0
    while t < 4.0:
        t = round(t + 0.016, 6)
        p.input.set_move(forward=1.0 if t < 1.0 or t >= 2.0 else 0.0)
        before = len(s.reports)
        p.tick(0.016, t)
        for r in s.reports[before:]:
            inflight.append((t + 2 * one_way, r[0]))             # the server relays each report back a round trip later
        if not injected and t >= 2.05:
            inflight.append((t + one_way, None))                  # its own update, carrying what it holds
            injected = True
        inflight.sort(key=lambda e: e[0])
        while inflight and inflight[0][0] <= t:
            _, pos = inflight.pop(0)
            pos = last_echo if pos is None else pos
            s.server_move(pos)
            last_echo = pos
    assert p.corrections == 0 and not p.predicting


# -- a refused step is about one step long; a knockback is a server move ---------------------------------------------

def test_a_knockback_straight_back_is_a_server_move_not_a_refused_step():
    s = flat_session()
    p = play.Play(s)                                             # auto
    p.tick(0.02, 0.0)
    p.input.set_move(forward=1.0)
    t = walk(p, 0.5, 0.0)
    pos = p.controller.position
    s.server_move((pos[0], pos[1] - 2.0, pos[2]))                # a script knockback, 2 m against the walk
    t = walk(p, 0.02, t)
    assert p.corrections == 1 and not p.predicting and p.controller.refused is None
    y = p.controller.position[1]
    walk(p, 0.1, t)
    assert p.controller.position[1] > y + 0.5                    # forward input works at once


@pytest.mark.parametrize("round_trip", [0.05, 0.15, 0.3])
def test_a_refused_step_at_the_links_round_trip_latches_and_turns_auto_on(round_trip):
    s = flat_session()
    s.round_trip = round_trip
    p = play.Play(s)
    p.tick(0.02, 0.0)
    p.input.set_move(forward=1.0)
    t = walk(p, 0.5, 0.0)
    pos = p.controller.position
    over = p.controller.scale.walk_speed * (round_trip + 0.04)     # ran on for a round trip and the server's pacing
    s.server_move((pos[0], pos[1] - over, pos[2]))
    t = walk(p, 0.02, t)
    assert p.predicting and p.controller.refused is not None
    y = p.controller.position[1]
    walk(p, 0.2, t)
    assert p.controller.position[1] == pytest.approx(y)          # held at the wall


def test_the_round_trip_is_measured_from_packet_headers():
    from reborn_protocol.link3d.bitstream import BitWriter
    from reborn_protocol.link3d.packets import PT_DATA, write_header
    from pyreborn3d.transport import RoundTrip

    def packet(seq, ack):
        w = BitWriter()
        write_header(w, 0, seq, ack, PT_DATA, 0, 0)
        return w.to_bytes()
    rt = RoundTrip()
    rt.received(b"\x00junk", 0.0)                                # not a data packet: ignored
    rt.sent(packet(10, 0), 1.0)
    rt.sent(packet(10, 0), 1.05)                                 # a resend keeps the first time
    rt.received(packet(3, 10), 1.2)
    assert rt.value == pytest.approx(0.2)
    rt.sent(packet(11, 3), 2.0)
    rt.received(packet(4, 11), 2.6)
    assert rt.value == pytest.approx(0.2 + 0.125 * 0.4)
    rt.received(packet(5, 11), 2.7)                              # the same ack again: no new sample
    assert rt.value == pytest.approx(0.25)
