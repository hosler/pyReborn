"""The 3D script host without a compiler: pose math, input, overrides, proxies, host objects.

Conventions under test (scratchpad/3d-client/hosted-server-scripts.md section 1.1): Z up, yaw 0
faces +Y and turns toward +X, ``eulerrotation`` is "pitch roll yaw" in radians, positive pitch
looks down, forward = (sin yaw cos pitch, cos yaw cos pitch, -sin pitch).
"""
import math
import os
import random
import subprocess
import sys
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '../..'))

import pytest  # noqa: E402
from reborn_protocol.link3d.objects import SkyState, SunState  # noqa: E402

from pyreborn.clock import Clock  # noqa: E402
from pyreborn.gs2_client.host_objects import HostObjectsMixin  # noqa: E402
from pyreborn.gs2_client.registry import _GS2_OBJECTS  # noqa: E402
from pyreborn3d.scripts import scene_overrides as so  # noqa: E402
from pyreborn3d.scripts.host3d import UPLINK_BURST, UplinkMeter  # noqa: E402
from pyreborn3d.scripts.input3d import (VK_DOWN, VK_F8, VK_LSHIFT, VK_SHIFT, VK_UP, InputSnapshot,  # noqa: E402
                                        ScriptInput, vk_from_glfw)
from pyreborn3d.scripts.proxies import CameraProxy, EnvironmentProxy, SceneObjectProxy  # noqa: E402
from pyreborn3d.scripts.runtime3d import SCRIPT_STEP, ScriptRuntime3D  # noqa: E402
from pyreborn3d.world import World, WorldObject  # noqa: E402

APPROX = dict(abs=1e-6)


def _vec(text):
    return tuple(float(t) for t in text.split())


def make_world():
    w = World()
    w.connected = True

    def add(index, cls, name, pos, axis=(0.0, 0.0, 1.0), angle=0.0):
        w.objects[index] = WorldObject(index, cls, name=name, position=pos, axis=axis, angle=angle)
        w.class_by_ghost[index] = cls

    add(1, "GameObject", "Crate", (1.0, 2.0, 0.5))
    add(2, "Camera", "Cam", (-3.0, 4.0, 2.8), angle=0.5)
    w.class_by_ghost[3] = "Sky"
    w.sky = SkyState(name="Sky", fog_color=(0.1, 0.2, 0.3))
    w.class_by_ghost[4] = "Sun"
    w.sun = SunState(name="Sun", direction=(0.0, 0.0, -1.0))
    w.class_by_ghost[5] = "TerrainBlock"
    w.control_index = 2
    w.camera_index = 2
    return w


def make_runtime(world=None):
    t = [1000.0]
    clock = Clock(source=lambda: t[0], wall_source=lambda: t[0])
    session = SimpleNamespace(world=world or make_world(), client=None)
    rt = ScriptRuntime3D(session, clock=clock, monotonic=lambda: t[0])
    return rt, t


# -- pose math, hand-computed --------------------------------------------------------------------

@pytest.mark.parametrize("pitch,yaw,expected", [
    (0.0, 0.0, (0.0, 1.0, 0.0)),                       # yaw 0 faces +Y
    (0.0, math.pi / 2, (1.0, 0.0, 0.0)),               # positive yaw turns toward +X
    (0.0, -math.pi / 2, (-1.0, 0.0, 0.0)),
    (0.0, math.pi, (0.0, -1.0, 0.0)),
    (0.5, 0.0, (0.0, 0.8775825618903728, -0.479425538604203)),   # positive pitch looks down
    (-0.5, 0.0, (0.0, 0.8775825618903728, 0.479425538604203)),
    (0.3, 0.7, (0.6154446635582734, 0.7306816499355124, -0.29552020666133955)),
])
def test_forward_from_euler(pitch, yaw, expected):
    assert so.forward_from_euler(pitch, yaw) == pytest.approx(expected, **APPROX)


@pytest.mark.parametrize("forward,pitch,yaw", [
    ((1.0, 1.0, 0.0), 0.0, math.pi / 4),
    ((0.0, 1.0, -1.0), math.pi / 4, 0.0),              # looking down: positive pitch
    ((0.0, -2.0, 0.0), 0.0, math.pi),
    ((0.0, 0.0, 0.0), 0.0, 0.0),
])
def test_euler_from_forward(forward, pitch, yaw):
    assert so.euler_from_forward(forward) == pytest.approx((pitch, yaw), **APPROX)


def test_euler_matrix_columns_are_right_forward_up():
    m = so.euler_matrix(0.0, 0.0, math.pi / 2)
    right = (m[0][0], m[1][0], m[2][0])
    forward = (m[0][1], m[1][1], m[2][1])
    up = (m[0][2], m[1][2], m[2][2])
    assert right == pytest.approx((0.0, -1.0, 0.0), **APPROX)
    assert forward == pytest.approx((1.0, 0.0, 0.0), **APPROX)
    assert up == pytest.approx((0.0, 0.0, 1.0), **APPROX)


def _rotvec(axis, angle):
    return tuple(c * angle for c in axis)


def test_axis_angle_uses_the_session_sense():
    # yaw alone is axis (0, 0, 1) with the same angle Session3D.set_own_transform sends
    assert _rotvec(*so.euler_to_axis_angle(0.0, 0.0, 0.8)) == pytest.approx((0.0, 0.0, 0.8), **APPROX)
    assert _rotvec(*so.euler_to_axis_angle(0.4, 0.0, 0.0)) == pytest.approx((0.4, 0.0, 0.0), **APPROX)
    assert so.axis_angle_to_euler((0.0, 0.0, 1.0), 1.0) == pytest.approx((0.0, 0.0, 1.0), **APPROX)
    assert so.axis_angle_to_euler((1.0, 0.0, 0.0), 0.3) == pytest.approx((0.3, 0.0, 0.0), **APPROX)
    assert so.axis_angle_to_euler((0.0, 0.0, 0.0), 1.0) == (0.0, 0.0, 0.0)
    assert so.axis_angle_to_euler((math.nan, 0.0, 1.0), 1.0) == (0.0, 0.0, 0.0)


def test_euler_axis_angle_round_trip():
    rng = random.Random(7)
    for _ in range(200):
        p = rng.uniform(-1.5, 1.5)
        r = rng.uniform(-3.0, 3.0)
        y = rng.uniform(-3.1, 3.1)
        axis, angle = so.euler_to_axis_angle(p, r, y)
        back = so.axis_angle_to_euler(axis, angle)
        want = so.euler_matrix(p, r, y)
        got = so.euler_matrix(*back)
        for i in range(3):
            assert got[i] == pytest.approx(want[i], abs=1e-6)


def test_number_text():
    assert so.format_vec((1.0, -0.0, 2.5)) == "1 0 2.5"
    assert so.format_vec((0.1234567, -3.0, 1e6)) == "0.123457 -3 1000000"
    assert so.parse_numbers("1 2,3", 3) == (1.0, 2.0, 3.0)
    assert so.parse_numbers([1.0, "2", 3], 3) == (1.0, 2.0, 3.0)
    assert so.parse_numbers("1 2", 3) is None
    assert so.parse_numbers("nan 0 0", 3) is None
    assert so.parse_numbers("inf 0 0", 3) is None
    assert so.parse_numbers("1e400 0 0", 3) is None
    assert so.parse_numbers(object(), 3) is None
    assert so.parse_numbers(" " * 300 + "1 2 3", 3) is None     # only the head of a string is read


# -- input ---------------------------------------------------------------------------------------

def test_input_held_and_pressed():
    inp = ScriptInput()
    inp.apply(InputSnapshot(keys=[VK_UP]))
    assert inp.held(38) and inp.pressed(38)
    inp.apply(InputSnapshot(keys=[VK_UP]))
    assert inp.held(38.0) and not inp.pressed(38)
    inp.apply(InputSnapshot(keys=[VK_LSHIFT]))
    assert inp.held(VK_SHIFT) and not inp.held(VK_UP)            # either Shift reads as 16
    inp.apply(None)                                              # no new input: state kept
    assert inp.held(VK_SHIFT)


def test_input_cleared_while_text_has_focus():
    inp = ScriptInput()
    inp.apply(InputSnapshot(keys=[VK_UP, VK_DOWN], right=True, mouse_x=5, mouse_y=7))
    inp.apply(InputSnapshot(keys=[VK_UP], right=True, mouse_x=9, mouse_y=11, text_focus=True))
    assert not inp.held(VK_UP) and not inp.right
    assert (inp.mouse_x, inp.mouse_y) == (9.0, 11.0)


def test_input_rejects_junk():
    inp = ScriptInput()
    inp.apply(InputSnapshot(keys=["x", None, 1e30, -5, 300, 38] + list(range(1, 200)),
                            mouse_x=math.nan, mouse_y=1e30))
    assert len(inp.held_keys) <= 66
    assert inp.mouse_x == 0.0 and inp.mouse_y == 100_000.0
    assert inp.held("junk") is False


def test_vk_from_glfw():
    assert [vk_from_glfw(k) for k in (265, 264, 263, 262, 266, 267, 256, 340, 344, 297, 65, 48)] == \
        [38, 40, 37, 39, 33, 34, 27, 0xA0, 0xA1, VK_F8, 65, 48]
    assert vk_from_glfw(999) == 0


# -- overrides -----------------------------------------------------------------------------------

def test_object_writes_validated_and_versioned():
    ov = so.SceneOverrides()
    assert ov.write_object(1, "position", "1 2 3")
    v1 = ov.version
    assert ov.write_object(1, "position", "1 2 3")              # unchanged: no bump
    assert ov.version == v1 and ov.stats.unchanged == 1
    assert not ov.write_object(1, "position", "nan 0 0")
    assert not ov.write_object(1, "position", "1 2")
    assert not ov.write_object(1, "scale", "inf 1 1")
    assert ov.write_object(1, "position", "1e9 -1e9 0")
    assert ov.objects[1].position == (1e6, -1e6, 0.0)            # clamped to POSITION_LIMIT
    assert ov.write_object(1, "eulerrotation", "0 0 7")
    assert ov.objects[1].euler[2] == pytest.approx(7 - 2 * math.pi)
    assert not ov.write_object(1, "shape", "../etc/passwd")
    assert ov.write_object(1, "shape", "ca662fdf.3ds")
    assert ov.write_object(1, "shadow", 0.0) and ov.objects[1].shadow is False
    assert ov.write_object(1, "g3dshaderkey", "abc") and ov.objects[1].props["g3dshaderkey"] == "abc"
    assert not ov.write_object(1, "owner", so.SceneOverrides())   # objects are never stored
    assert ov.stats.rejected == 5


def test_free_property_and_text_caps():
    ov = so.SceneOverrides()
    for i in range(so.MAX_FREE_PROPS + 10):
        ov.write_object(1, "p%d" % i, i)
    assert len(ov.objects[1].props) == so.MAX_FREE_PROPS
    ov.write_object(1, "p0", "x" * 100_000)
    assert len(ov.objects[1].props["p0"]) == so.PROP_TEXT_MAX
    ov.write_object(1, "vertexshader", "y" * 100_000 + "\n")
    assert len(ov.objects[1].shaders["vertexshader"]) == so.SHADER_TEXT_MAX
    assert ov.stats.shader_writes == 1


def test_write_budget_per_step():
    ov = so.SceneOverrides()
    ov.begin_step()
    accepted = sum(ov.write_object(1, "position", "%d 0 0" % i) for i in range(10_000))
    assert accepted == so.WRITES_PER_STEP
    assert ov.objects[1].position == (so.WRITES_PER_STEP - 1, 0.0, 0.0)
    ov.begin_step()
    assert ov.write_object(1, "position", "5 5 5")


def test_environment_writes():
    ov = so.SceneOverrides()
    assert ov.write_environment("sky", "fogColor", "0.5 0.25 2 1")
    assert ov.sky.values["fogcolor"] == (0.5, 0.25, 1.0, 1.0)     # colours clamped to [0, 1]
    assert ov.write_environment("sky", "useskytextures", False)
    assert ov.write_environment("sun", "direction", "0 0 -2")
    assert ov.sun.values["direction"] == (0.0, 0.0, -1.0)
    assert not ov.write_environment("sun", "direction", "0 0 0")
    assert not ov.write_environment("sun", "color", "nan 1 1")
    assert ov.write_environment("sky", "pixelshader", "void main(){}")
    assert ov.sky.shaders["pixelshader"] == "void main(){}"


# -- proxies -------------------------------------------------------------------------------------

def test_mission_group_and_proxies():
    rt, _t = make_runtime()
    group = rt.scene.mission_group()
    assert [p.get("name") for p in group] == ["Crate", "Cam", "Sky", "Sun"]
    assert isinstance(group[1], CameraProxy) and isinstance(group[2], EnvironmentProxy)
    assert rt.scene.mission_group()[0] is group[0]               # cached: identity holds
    crate = group[0]
    assert isinstance(crate, SceneObjectProxy)
    assert _vec(crate.get("position")) == (1.0, 2.0, 0.5)
    assert crate.get("scale") == "1 1 1"
    crate.set("position", "4 5 6")
    assert _vec(crate.get("position")) == (4.0, 5.0, 6.0)
    assert rt.session.world.objects[1].position == (1.0, 2.0, 0.5)   # the world itself is untouched
    assert crate.get("nosuchmember") is None
    assert rt.overrides.stats.unknown_reads == 1
    crate.set("name", "Other")
    assert crate.get("name") == "Crate"
    sky = group[2]
    assert _vec(sky.get("fogcolor")) == pytest.approx((0.1, 0.2, 0.3))
    sky.set("fogColor", "1 0 0 1")
    assert sky.get("fogColor") == "1 0 0 1"


def test_camera_proxy_conventions():
    rt, _t = make_runtime()
    cam = rt.scene.camera()
    assert cam is rt.scene.server_connection.get("camera")
    # world: axis (0, 0, 1), angle 0.5 -> yaw 0.5
    assert _vec(cam.get("eulerrotation")) == pytest.approx((0.0, 0.0, 0.5))
    assert _vec(cam.get("forwardVector")) == pytest.approx((math.sin(0.5), math.cos(0.5), 0.0), abs=1e-6)
    cam.set("eulerrotation", "0.5 0 1.5707963")
    assert _vec(cam.get("forwardvector")) == pytest.approx((0.877583, 0.0, -0.479426), abs=1e-6)
    assert _vec(cam.get("upvector")) == pytest.approx((0.479426, 0.0, 0.877583), abs=1e-6)
    cam.set("position", "1 2 3")
    assert rt.scene.camera_pose is None                           # not committed yet
    cam.set("cameramode", "FREE")
    cam.get("updatePosition")()
    pose = rt.scene.camera_pose
    assert pose.position == (1.0, 2.0, 3.0) and pose.mode == "free"
    assert (pose.pitch, pose.roll, pose.yaw) == pytest.approx((0.5, 0.0, 1.5707963))
    assert rt.drives_control
    cam.set("position", "inf 0 0")
    assert _vec(cam.get("position")) == (1.0, 2.0, 3.0)


def test_host_objects_and_predicates():
    rt, _t = make_runtime()
    host = rt.host
    assert host.get_object("ServerConnection") is rt.scene.server_connection
    assert isinstance(host.get_object("MissionGroup"), list)
    rt.session.world.connected = False
    assert host.get_object("ServerConnection") is None
    assert host.get_object("missiongroup") is None
    rt.session.world.connected = True
    # The mode predicates are registry keys the scripts type; take them from the registry.
    modes = [n for n, fn in _GS2_OBJECTS.items() if fn is HostObjectsMixin._obj_legacy_modes]
    assert len(modes) == 2
    for name in modes:
        assert host.get_object(name) == (1.0 if name.endswith("3d") else 0.0)
    rt.step(0, 0.0, InputSnapshot(mouse_x=12, mouse_y=34, right=True, window_width=1280, window_height=720))
    assert host.get_object("mousescreenx") == 12.0 and host.get_object("mousescreeny") == 34.0
    assert host.get_object("rightmousebutton") is True and host.get_object("mousebuttons") == 4.0
    assert host.get_object("screenwidth") == 1280.0
    assert host.get_object("player").get("camera") is rt.scene.camera()


def test_uplink_meter():
    now = [0.0]
    meter = UplinkMeter(lambda: now[0])
    assert sum(meter.take() for _ in range(100)) == UPLINK_BURST
    now[0] += 0.5
    assert sum(meter.take() for _ in range(100)) == 10


def test_step_runs_one_pass_per_frame_with_frame_time():
    rt, t = make_runtime()
    ran = 0
    for _ in range(60):                                          # one second at 60 fps
        t[0] += 1 / 60
        ran += rt.step(t[0], 1 / 60).ran_pass
    assert ran == 60                                             # timers may fire every frame
    assert rt.step(t[0], 10.0).ran_pass and rt.step(t[0], math.nan).ran_pass is False
    assert rt.step(t[0], 0.0).ran_pass is False                  # no frame time: no timer advances
    assert SCRIPT_STEP == pytest.approx(1 / 15)                  # what the very first pass advances


def test_import_pulls_no_graphics():
    code = ("import sys, pyreborn3d, pyreborn3d.scripts.runtime3d; "
            "bad = [m for m in ('numpy', 'moderngl', 'glfw', 'pygame', 'OpenGL') if m in sys.modules]; "
            "print(bad)")
    root = os.path.join(os.path.dirname(__file__), '../..')
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60, cwd=root)
    assert done.stdout.strip() == "[]", done.stderr
