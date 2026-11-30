"""LOCAL ONLY: the hosted 3D test server's four captured scripts in the 3D script runtime.

The scripts are third-party content and stay outside the repository; this module reads them from
the session scratch directory named below (or ``PYREBORN3D_CAPTURED_SCRIPTS``) and skips when it
does not exist. It holds "walk forward" for two seconds of script time against a world with the
objects the probe saw, and checks that the avatar moved, the camera follows it and the avatar's
state went up as a ``g3dplayer`` text line.
"""
import math
import os
import sys
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '../..'))

import pytest  # noqa: E402

#: The capture session's scratch directory: /tmp/claude-<uid>/<workspace path with "/" as "-">/
#: <session>/scratchpad/sharpscripts/bin (the workspace is this checkout's parent directory).
_WORKSPACE = os.path.abspath(os.path.join(os.path.dirname(__file__), "../../.."))
CAPTURE = os.environ.get(
    "PYREBORN3D_CAPTURED_SCRIPTS",
    os.path.join("/tmp", "claude-%d" % os.getuid(), _WORKSPACE.replace("/", "-"),
                 "1abf93a9-f17a-4b7d-8392-354c6d810840", "scratchpad", "sharpscripts", "bin"))
if not os.path.isdir(CAPTURE):
    pytest.skip("captured 3D scripts not present (local-only check)", allow_module_level=True)

from reborn_protocol.link3d.bigdata import TextMessage  # noqa: E402
from reborn_protocol.link3d.objects import SkyState, SunState  # noqa: E402

from pyreborn.clock import Clock  # noqa: E402
from pyreborn3d.scripts.input3d import VK_UP, InputSnapshot  # noqa: E402
from pyreborn3d.scripts.runtime3d import ScriptRuntime3D  # noqa: E402
from pyreborn3d.world import World, WorldObject  # noqa: E402

#: (file stem, weapon name), in the order the text channel delivered them.
WEAPONS = [(stem, stem.replace("_", "/", 1) if stem.startswith("-G3D_") else stem)
           for stem in ("-gr_movement", "-G3D_FreeCamera", "-G3D_Atmosphere", "-G3D_Player")]
LINK = 5
START = (2.0, -2.0, 0.01)


def _world():
    w = World()
    w.connected = True

    def add(index, cls, name, pos):
        w.objects[index] = WorldObject(index, cls, name=name, position=pos)
        w.class_by_ghost[index] = cls

    add(1, "GameObject", "KokiriForest", (0.0, 0.0, 0.0))
    for i, pos in enumerate(((-1.2, -2.4, 1.17), (3.3, -2.3, 1.17), (6.1, -4.5, 1.17))):
        add(2 + i, "GameObject", "PathLantern%d" % i, pos)
    add(LINK, "GameObject", "ChildLink", START)
    add(6, "Camera", "TestCamera", (-3.0, 4.0, 2.8))
    w.class_by_ghost[7] = "Sky"
    w.sky = SkyState(name="Sky")
    w.class_by_ghost[8] = "Sun"
    w.sun = SunState(name="Sun")
    w.control_index = w.camera_index = 6
    return w


def test_captured_scripts_walk_the_avatar():
    paths = [os.path.join(CAPTURE, stem + ".gs2bc") for stem, _ in WEAPONS]
    if not all(os.path.isfile(p) for p in paths):
        pytest.skip("capture incomplete")
    t = [1_800_000_000.0]
    clock = Clock(source=lambda: t[0], wall_source=lambda: t[0])
    rt = ScriptRuntime3D(SimpleNamespace(world=_world(), client=None), clock=clock,
                         monotonic=lambda: t[0])
    # The clock flag Atmosphere reads. Its listing accepts exactly three fields (time > 0, hour in
    # [0, 24), rate >= 0) and ignores anything else, so the 4-field value the capture received
    # (under a different name) would never light the scene; this uses the 3-field shape.
    rt.gs1._shared["server"].recv("serverr.g3dclock", "1793345887,17,0.01")
    for (stem, name), path in zip(WEAPONS, paths):
        with open(path, "rb") as f:
            data = f.read()
        rt.on_text_message(TextMessage("", "addweapon", name, b"\x20" * 5))
        rt.on_text_message(TextMessage("", "weaponscript", name, data))
    assert len(rt.gs2.vms["weapon"]) == 4

    dt = 1 / 60
    lines = []
    out = None
    for _ in range(60):                                   # one idle second: the avatar is taken over
        t[0] += dt
        out = rt.step(t[0], dt, InputSnapshot())
        lines += out.uplink
    idle = rt.overrides.objects[LINK].position
    for _ in range(120):                                  # two seconds holding Up
        t[0] += dt
        out = rt.step(t[0], dt, InputSnapshot(keys=[VK_UP]))
        lines += out.uplink
    link = rt.overrides.objects[LINK]
    cam = out.camera
    moved = math.dist(idle[:2], link.position[:2])
    eye_to_link = [link.position[i] - cam.position[i] for i in range(3)]
    distance = math.sqrt(sum(c * c for c in eye_to_link))
    facing = (cam.forward[0] * eye_to_link[0] + cam.forward[1] * eye_to_link[1]) / max(
        1e-9, math.hypot(*cam.forward[:2]) * math.hypot(*eye_to_link[:2]))
    states = [ln for ln in lines if ln.fields[1:3] == ("g3dplayer", "state")]
    print("\nidle", idle, "after", link.position, "moved", round(moved, 3), "shape", link.shape,
          "scale", link.scale)
    print("camera", cam.position, "pitch", round(cam.pitch, 4), "yaw", round(cam.yaw, 4), "mode", cam.mode,
          "distance", round(distance, 3), "facing", round(facing, 3), "drives", out.drives_control)
    print("state lines", len(states), "first", states[0].fields if states else None,
          "last", states[-1].fields if states else None)
    print("sky", rt.overrides.sky.values, "sun", rt.overrides.sun.values)
    print("stats", rt.overrides.stats, "passes", rt.passes,
          "shader objects", sorted(i for i, o in rt.overrides.objects.items() if o.shaders))
    assert idle == pytest.approx(START)
    assert link.shape == "ca662fdf.3ds"
    assert moved > 0.5
    assert 0.5 < distance < 2.5 and facing > 0.9
    assert cam.mode == "free" and out.drives_control
    assert states and states[0].fields[0] == "-G3D/Player"
    assert "fogcolor" in rt.overrides.sky.values and "direction" in rt.overrides.sun.values
