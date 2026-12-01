"""The 3D script host running real compiled GS2 (scripts written for these tests).

Skips as a whole when the gs2test compiler is not built (see gs2_compiler.py).
"""
import os
import sys
import time
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '../..'))

import pytest  # noqa: E402
from reborn_protocol.gs2 import GS2VM  # noqa: E402
from reborn_protocol.gs2.compiler import Gs2Compiler  # noqa: E402
from reborn_protocol.link3d.bigdata import TextMessage  # noqa: E402
from reborn_protocol.link3d.objects import SkyState, SunState  # noqa: E402

from pyreborn.clock import Clock  # noqa: E402
from pyreborn.player import Player  # noqa: E402
from pyreborn3d.scripts import scene_overrides as so  # noqa: E402
from pyreborn3d.scripts.host3d import UPLINK_BURST  # noqa: E402
from pyreborn3d.scripts.input3d import VK_UP, InputSnapshot  # noqa: E402
from pyreborn3d.scripts.runtime3d import MAX_SCRIPT_BYTES, SCRIPT_STEP, ScriptRuntime3D  # noqa: E402
from pyreborn3d.world import World, WorldObject  # noqa: E402

from .gs2_compiler import require_compiler  # noqa: E402

COMPILER = Gs2Compiler(require_compiler())


def compile_gs2(source):
    blob = COMPILER.compile(source)
    assert blob is not None, COMPILER.last_error
    return blob


def make_world():
    w = World()
    w.connected = True
    for index, cls, name, pos in ((1, "GameObject", "Crate", (1.0, 2.0, 0.5)),
                                  (2, "GameObject", "Lamp", (0.0, 0.0, 0.0)),
                                  (3, "Camera", "Cam", (0.0, -5.0, 2.0))):
        w.objects[index] = WorldObject(index, cls, name=name, position=pos)
        w.class_by_ghost[index] = cls
    w.class_by_ghost[4] = "Sky"
    w.sky = SkyState(name="Sky")
    w.class_by_ghost[5] = "Sun"
    w.sun = SunState(name="Sun")
    w.control_index = w.camera_index = 3
    return w


class FakeClient:
    """The slice of pyreborn's Client the script runtimes touch."""

    def __init__(self, t):
        self.clock = Clock(source=lambda: t[0], wall_source=lambda: t[0])
        self.connected = True
        self._in_update = False
        self.gs2_bytecode = {"weapon": {}, "class": {}, "npc": {}, "gani": {}}
        self.sent_text = []
        self.weapon_requests = []
        self._listeners = {}
        self.player = Player()
        self.npcs = {}

    def npc_range_filter(self):
        return lambda npc: True

    def add_listener(self, slot, fn):
        self._listeners.setdefault(slot, []).append(fn)
        return lambda: self._listeners[slot].remove(fn)

    def deliver_weapon(self, name, blob):
        self.gs2_bytecode["weapon"][name] = blob
        for fn in list(self._listeners.get("on_gs2_bytecode", [])):
            fn("weapon", name, blob)

    def send_server_text(self, request, text):
        self.sent_text.append(text)
        return True

    def request_weapon_bytecode(self, name):
        self.weapon_requests.append(name)
        return True


def make_runtime(client=False, world=None):
    t = [1_800_000_000.0]
    fake = FakeClient(t) if client else None
    session = SimpleNamespace(world=world or make_world(), client=fake)
    if fake is None:
        clock = Clock(source=lambda: t[0], wall_source=lambda: t[0])
        rt = ScriptRuntime3D(session, clock=clock, monotonic=lambda: t[0])
    else:
        rt = ScriptRuntime3D(session, monotonic=lambda: t[0])
    return rt, t


def load(rt, name, source):
    vm = rt.gs2.load_bytecode("weapon", name, compile_gs2(source))
    assert vm is not None
    return vm


def run(rt, t, passes, snapshot=None):
    out = None
    for _ in range(passes):
        t[0] += SCRIPT_STEP
        out = rt.step(t[0], SCRIPT_STEP, snapshot)
        assert out.ran_pass
    return out


def vec(text):
    return tuple(float(c) for c in text.split())


TICKER = """
function onCreated() { setTimer(0.05); }
function onTimeout() {
  setTimer(0.05);
  %s
}
"""


def test_mission_group_find_by_name_and_move():
    rt, t = make_runtime()
    load(rt, "-Mover", TICKER % """
      if (!isobject("MissionGroup")) return;
      if (this.crate == null) {
        for (temp.o : MissionGroup) {
          if (temp.o.name == "Crate") this.crate = temp.o;
        }
      }
      temp.p = this.crate.position.tokenize(" ,");
      this.crate.position = format("%f %f %f", temp.p[0] + 1, temp.p[1], temp.p[2] + 0.25);
      this.count = MissionGroup.size();
    """)
    version = rt.overrides.version
    out = run(rt, t, 3)
    assert out.overrides.objects[1].position == pytest.approx((4.0, 2.0, 1.25))
    assert out.overrides.version > version
    assert rt.session.world.objects[1].position == (1.0, 2.0, 0.5)
    assert rt.gs2.vms["weapon"]["-mover"].this.get("count") == 5        # Crate, Lamp, Cam, Sky, Sun
    assert 2 not in out.overrides.objects                               # Lamp untouched


def test_chase_camera_with_forward_vector_and_update_position():
    rt, t = make_runtime()
    load(rt, "-Chase", TICKER % """
      temp.cam = ServerConnection.camera;
      if (temp.cam == null) return;
      for (temp.o : MissionGroup) if (temp.o.name == "Crate") temp.target = temp.o.position.tokenize(" ");
      temp.cam.cameramode = "free";
      temp.cam.eulerrotation = "0.2 0 0.6";
      temp.f = temp.cam.forwardVector.tokenize(" ,");
      temp.cam.position = format("%.6f %.6f %.6f", temp.target[0] - 2*temp.f[0],
                                 temp.target[1] - 2*temp.f[1], temp.target[2] - 2*temp.f[2]);
      temp.cam.updatePosition();
    """)
    out = run(rt, t, 1)
    pose = out.camera
    assert pose is not None and pose.mode == "free"
    # forward(0.2, 0.6) = (0.553387, 0.808884, -0.198669); eye = (1, 2, 0.5) - 2 * forward
    assert pose.position == pytest.approx((-0.106774, 0.382232, 0.897339), abs=2e-6)
    assert (pose.pitch, pose.yaw) == pytest.approx((0.2, 0.6))
    assert pose.forward == pytest.approx((0.553387, 0.808884, -0.198669), abs=2e-6)
    assert out.drives_control is True                                   # the Camera is the control object


def test_keydown2_reads_held_and_mouse():
    rt, t = make_runtime()
    vm = load(rt, "-Keys", TICKER % """
      if (keydown2(38, true)) this.up++;
      if (keydown2(38, false)) this.upplain++;
      if (rightmousebutton) this.drag += mousescreenx;
    """)
    held = InputSnapshot(keys=[VK_UP], right=True, mouse_x=3)
    run(rt, t, 5, held)
    assert vm.this.get("up") == 5 and vm.this.get("upplain") == 5      # edge semantics would give 1
    assert vm.this.get("drag") == 15
    run(rt, t, 3, InputSnapshot(keys=[VK_UP], right=True, mouse_x=3, text_focus=True))
    assert vm.this.get("up") == 5 and vm.this.get("drag") == 15
    run(rt, t, 2, InputSnapshot())
    assert vm.this.get("up") == 5


def test_sendtext_keeps_the_tcp_path_rate_limited():
    rt, t = make_runtime(client=True)
    load(rt, "-Talker", TICKER % """
      for (temp.i = 0; temp.i < 50; temp.i++) sendtext("probe", "state", temp.i);
      temp.long = "0123456789";
      for (temp.i = 0; temp.i < 5; temp.i++) temp.long = temp.long @ temp.long;
      sendtext("probe", "long", temp.long);
    """)
    out = run(rt, t, 1)
    client = rt.session.client
    assert len(client.sent_text) == UPLINK_BURST
    assert client.sent_text[0] == "-Talker\nprobe\nstate\n0"
    assert len(out.uplink) == UPLINK_BURST and all(line.delivered for line in out.uplink)
    assert out.uplink[3].fields == ("-Talker", "probe", "state", "3")
    assert rt.meter.refused == 50 - UPLINK_BURST
    assert rt.host.uplink_too_long == 1
    out = run(rt, t, 1)                                                 # 1/15 s later: one token back
    assert len(out.uplink) == 1


def test_sendtext_without_tcp_is_reported_not_sent():
    rt, t = make_runtime()
    load(rt, "-Talker", TICKER % 'sendtext("probe", "state", "1");')
    out = run(rt, t, 1)
    assert [(line.fields, line.delivered) for line in out.uplink] == [
        (("-Talker", "probe", "state", "1"), False)]


def test_sky_and_sun_writes():
    rt, t = make_runtime()
    load(rt, "-Sky", TICKER % """
      for (temp.o : MissionGroup) {
        if (temp.o.name == "Sky") temp.sky = temp.o;
        if (temp.o.name == "Sun") temp.sun = temp.o;
      }
      temp.sky.fogColor = "0.5 0.25 0.125 1";
      temp.sky.fogVolume1 = "30 -1000 1000";
      temp.sky.useskytextures = false;
      temp.sky.pixelshader = "void main() { gl_FragColor = vec4(1.0); }";
      temp.sun.direction = format("%f %f %f", 0, 3, -4);
      temp.sun.color = "1 0.9 0.8 1";
      temp.sun.ambient = "0.2 0.2 0.3 1";
      this.readback = temp.sky.fogColor;
    """)
    run(rt, t, 1)
    sky, sun = rt.overrides.sky, rt.overrides.sun
    assert sky.values["fogcolor"] == (0.5, 0.25, 0.125, 1.0)
    assert sky.values["fogvolume1"] == (30.0, -1000.0, 1000.0)
    assert sky.values["useskytextures"] is False
    assert sky.shaders["pixelshader"].startswith("void main()")
    assert sun.values["direction"] == pytest.approx((0.0, 0.6, -0.8))
    assert sun.values["color"] == (1.0, 0.9, 0.8, 1.0)
    assert sun.values["ambient"] == (0.2, 0.2, 0.3, 1.0)
    assert rt.gs2.vms["weapon"]["-sky"].this.get("readback") == "0.5 0.25 0.125 1"
    version = rt.overrides.version
    run(rt, t, 1)                                                       # the same writes again
    assert rt.overrides.version == version


def test_hostile_writes_are_validated_and_bounded():
    rt, t = make_runtime()
    load(rt, "-Hostile", TICKER % """
      for (temp.o : MissionGroup) if (temp.o.name == "Crate") temp.c = temp.o;
      temp.c.position = "nan 1 1";
      temp.c.position = "1e999 2 3";
      temp.c.scale = "nan nan nan";
      temp.c.eulerrotation = {0, 0};
      temp.big = "x";
      for (temp.i = 0; temp.i < 20; temp.i++) temp.big = temp.big @ temp.big;
      temp.c.shape = temp.big;
      temp.c.note = temp.big;
      temp.c.vertexshader = temp.big;
      for (temp.i = 0; temp.i < 10000; temp.i++) temp.c.position = format("%d 0 0", temp.i);
    """)
    run(rt, t, 1)
    ov = rt.overrides.objects[1]
    assert ov.scale is None and ov.euler is None and ov.shape is None
    assert len(ov.props["note"]) == so.PROP_TEXT_MAX
    assert len(ov.shaders["vertexshader"]) == so.SHADER_TEXT_MAX
    stats = rt.overrides.stats
    assert stats.rejected >= 5
    assert stats.over_budget > 0
    assert ov.position == (so.WRITES_PER_STEP - 8, 0.0, 0.0)            # 7 earlier writes + 0-based
    run(rt, t, 1)                                                       # the budget is per step
    assert stats.over_budget > 0


def test_infinite_loop_is_cut_and_other_scripts_keep_running():
    rt, t = make_runtime()
    load(rt, "-Spin", TICKER % "while (true) { this.n++; }")
    load(rt, "-Mover", TICKER % """
      for (temp.o : MissionGroup) if (temp.o.name == "Lamp") temp.o.position = "7 8 9";
    """)
    started = time.monotonic()
    run(rt, t, 1)
    assert time.monotonic() - started < 30
    assert rt.gs2.vms["weapon"]["-spin"].this.get("n") <= GS2VM.max_ops
    assert rt.overrides.objects[2].position == (7.0, 8.0, 9.0)


def test_tcp_and_text_channel_copies_load_once():
    rt, t = make_runtime(client=True)
    client = rt.session.client
    blob = compile_gs2("function onCreated() { this.created++; echo(\"made\"); }")
    client.deliver_weapon("-Dup", blob)
    vm = rt.gs2.vms["weapon"]["-dup"]
    rt.on_text_message(TextMessage("", "addweapon", "-Dup", b"\x20" * 5))
    rt.on_text_message(SimpleNamespace(message=TextMessage("", "weaponscript", "-Dup", blob)))
    assert rt.gs2.vms["weapon"]["-dup"] is vm and vm.this.get("created") == 1
    assert rt.gs2.duplicate_scripts == 1
    # text first, TCP second
    other = compile_gs2("function onCreated() { this.created++; }")
    rt.on_text_message(TextMessage("", "weaponscript", "-Text", other))
    client.deliver_weapon("-Text", other)
    assert rt.gs2.vms["weapon"]["-text"].this.get("created") == 1 and rt.text_weapons == 1
    # bounds
    rt.on_text_message(TextMessage("", "weaponscript", "-Huge", b"\0" * (MAX_SCRIPT_BYTES + 1)))
    rt.on_text_message(TextMessage("", "weaponscript", "", other))
    rt.on_text_message(TextMessage("", "weaponscript", "-Bad", b"not bytecode"))
    assert "-huge" not in rt.gs2.vms["weapon"] and "-bad" not in rt.gs2.vms["weapon"]


def test_weapon_count_is_capped():
    rt, _t = make_runtime()
    blob = compile_gs2("function onCreated() { this.x = 1; }")
    for i in range(80):
        rt.on_text_message(TextMessage("", "weaponscript", "-W%d" % i, blob))
    assert len(rt.gs2.vms["weapon"]) == 64


def test_findweapon_never_blocks_the_frame():
    rt, t = make_runtime(client=True)
    vm = load(rt, "-Finder", TICKER % 'this.found = findweapon("-Missing"); this.self = findweapon("-Finder");')
    started = time.monotonic()
    run(rt, t, 3)
    assert time.monotonic() - started < 2.0
    assert vm.this.get("found") == 0.0 and vm.this.get("self") is vm.this
    assert rt.session.client.weapon_requests == []                      # a lookup, not a fetch


def test_sleep_does_not_block():
    rt, t = make_runtime(client=True)
    vm = load(rt, "-Sleeper", "function onCreated() { this.a = 1; sleep(1); this.b = 1; }")
    started = time.monotonic()
    for _ in range(40):
        run(rt, t, 1)
    assert time.monotonic() - started < 5.0
    assert vm.this.get("a") == 1 and vm.this.get("b") == 1


def test_player_has_the_camera():
    rt, t = make_runtime()
    vm = load(rt, "-Who", TICKER % """
      this.hascam = (player.camera != null);
      this.cammode = player.camera.cameramode;
    """)
    run(rt, t, 1)
    assert vm.this.get("hascam") in (1, 1.0, True)
    assert vm.this.get("cammode") == ""


# -- facing: a script's eulerrotation on an object, as drawn ------------------------------------------

def test_scripted_heading_faces_the_way_the_object_moves():
    """A script that walks the Crate along its heading (x += sin h, y += cos h) and writes "0 0 <pi - h>"
    (the form a model whose face looks along -y at rest needs) gets a drawn face along the walk."""
    import math

    import numpy as np

    from pyreborn3d.render import space
    from pyreborn3d.world import effective_object
    rt, t = make_runtime()
    vm = load(rt, "-Walker", TICKER % """
      if (this.crate == null) for (temp.o : MissionGroup) if (temp.o.name == "Crate") this.crate = temp.o;
      temp.p = this.crate.position.tokenize(" ");
      this.crate.position = format("%f %f %f", temp.p[0] + sin(this.h) * 0.1, temp.p[1] + cos(this.h) * 0.1, temp.p[2]);
      this.crate.eulerrotation = format("0 0 %f", 3.141592653 - this.h);
    """)
    for degrees in (0.0, 90.0, 180.0, 270.0, 37.0):
        h = math.radians(degrees)
        vm.this.set("h", h)
        before = rt.overrides.objects[1].position if 1 in rt.overrides.objects else (1.0, 2.0, 0.5)
        run(rt, t, 1)
        ov = rt.overrides.objects[1]
        moved = np.subtract(ov.position, before)[:2]
        eff = effective_object(rt.session.world.objects[1], ov)
        face = space.model_matrix(eff.position, eff.axis, eff.angle, eff.scale)[:3, :3] @ np.array([0.0, -1, 0])
        assert np.allclose(moved / np.linalg.norm(moved), (math.sin(h), math.cos(h)), atol=1e-4), degrees
        assert np.allclose(face, (math.sin(h), math.cos(h), 0.0), atol=1e-6), degrees


# -- pass rate: a script that asks for every frame gets every frame -----------------------------------

def test_a_016_timer_moves_an_object_every_frame_at_60_fps():
    from pyreborn3d.world import resolved_override
    rt, t = make_runtime()
    vm = load(rt, "-Smooth", """
      function onCreated() { this.start = timevar2; this.last = timevar2; setTimer(0.016); }
      function onTimeout() {
        setTimer(0.016);
        temp.now = timevar2;
        this.gap = temp.now - this.last;
        this.last = temp.now;
        if (this.crate == null) for (temp.o : MissionGroup) if (temp.o.name == "Crate") this.crate = temp.o;
        this.crate.position = format("%f 0 0", temp.now - this.start);
        this.fired++;
      }
    """)
    out = rt.step(t[0], 0.0)                           # the first step runs a pass
    versions, resolved, gaps = [], set(), []
    for _ in range(60):                                # one second at 60 frames
        t[0] += 1 / 60
        out = rt.step(t[0], 1 / 60)
        ov = out.overrides.objects.get(1)
        if ov is not None:
            versions.append(ov.version)
            resolved.add(resolved_override(ov).position)
        gaps.append(vm.this.get("gap"))
    changes = sum(1 for a, b in zip(versions, versions[1:]) if a != b)
    assert changes >= 55 and len(resolved) >= 55
    assert vm.this.get("fired") >= 58
    # the script's own clock moves with real time: one frame between two timeouts
    assert sorted(g for g in gaps if g)[len(gaps) // 2] == pytest.approx(1 / 60, abs=1e-6)


def test_an_event_that_outgrows_its_slice_finishes_in_the_same_pass_while_the_frame_has_room():
    """A timer's event that is suspended at the end of its slice goes on within the pass, not a frame
    later (the hosted player script writes the avatar's pose at the end of its long step)."""
    rt, t = make_runtime()
    rt.scheduler.slice_ops = 4_000
    vm = load(rt, "-Long", """
      function onCreated() { this.done = 0; setTimer(0.016); }
      function onTimeout() {
        temp.i = 0;
        while (temp.i < 3000) temp.i++;
        this.done = this.done + 1;
      }
    """)
    t[0] += 1 / 60
    rt.step(t[0], 1 / 60)                             # the first pass: the timer fires, the event spans slices
    assert rt.scheduler.stats.preempted >= 2
    assert vm.this.get("done") == 1
    assert not rt._pending_work()
