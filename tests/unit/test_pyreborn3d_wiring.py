"""The 3D client's wiring of the server-script runtime: input mapping, the script camera, override
precedence and lifetime, the built-in controller standing down, flags, overlay uploads and server shaders."""
import math
import os
import sys
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '../..'))

import pytest  # noqa: E402
from reborn_protocol.link3d import GhostCreated, GhostDeleted, GhostUpdated  # noqa: E402
from reborn_protocol.link3d.bigdata import TextMessage  # noqa: E402
from reborn_protocol.link3d.objects import GameObjectState, SunState  # noqa: E402

from pyreborn.clock import Clock  # noqa: E402
from pyreborn.player import Player  # noqa: E402
from pyreborn3d import controls as C  # noqa: E402
from pyreborn3d.demo import DemoScript  # noqa: E402
from pyreborn3d.play import Play  # noqa: E402
from pyreborn3d.scripts.scene_overrides import CameraPose, SceneOverrides  # noqa: E402
from pyreborn3d.session import Session3D, script_flags  # noqa: E402
from pyreborn3d.world import World, WorldObject, effective_environment, effective_object  # noqa: E402

np = pytest.importorskip("numpy")
from pyreborn3d.render import space  # noqa: E402


# -- the script input mapping ---------------------------------------------------------------------------------

def _pad(lx=0.0, ly=0.0, rx=0.0, ry=0.0, l2=-1.0, r2=-1.0, buttons=()):
    pressed = [0] * 15
    for b in buttons:
        pressed[b] = 1
    return (lx, ly, rx, ry, l2, r2), tuple(pressed)


def test_wasd_are_arrows_only_while_scripts_drive():
    w, a = ord("W"), ord("A")
    assert C.script_input({w, a}, drives=True).keys == {w, a, C.VK_UP, C.VK_LEFT}
    assert C.script_input({w, a}, drives=False).keys == {w, a}
    assert C.script_input({C.VK_DOWN, C.VK_SHIFT}, drives=True).keys == {C.VK_DOWN, C.VK_SHIFT}


def test_left_stick_holds_arrows_and_a_partial_tilt_holds_shift():
    axes, buttons = _pad(ly=-1.0)                       # full tilt up: walk, no Shift
    assert C.script_input((), axes, buttons).keys == {C.VK_UP}
    axes, buttons = _pad(ly=-0.5)                       # half tilt: slow walk
    assert C.script_input((), axes, buttons).keys == {C.VK_UP, C.VK_SHIFT}
    axes, buttons = _pad(lx=0.7, ly=0.7)                # down-right diagonal: two arrows
    assert C.script_input((), axes, buttons).keys == {C.VK_DOWN, C.VK_RIGHT}
    axes, buttons = _pad(lx=0.1, ly=-0.1)               # inside the dead zone
    assert C.script_input((), axes, buttons).keys == frozenset()
    axes, buttons = _pad(lx=-0.3)                       # just past the zone, below the arrow threshold
    assert C.script_input((), axes, buttons).keys == frozenset()


def test_right_stick_is_a_right_button_drag_at_a_fixed_rate():
    axes, buttons = _pad(rx=1.0)
    out = C.script_input((), axes, buttons, 0.1, (10.0, 20.0))
    assert out.right
    assert out.offset == pytest.approx((10.0 + C.PAD_DRAG_PX_PER_S * 0.1, 20.0))
    axes, buttons = _pad(ry=1.0)
    assert C.script_input((), axes, buttons, 0.1).offset[1] > 0                  # stick down: mouse down
    assert C.script_input((), axes, buttons, 0.1, invert_y=True).offset[1] < 0
    axes, buttons = _pad()
    still = C.script_input((), axes, buttons, 0.1, (5.0, 6.0))
    assert not still.right and still.offset == (5.0, 6.0)
    axes, buttons = _pad(rx=1.0)
    assert C.script_input((), axes, buttons, 1e9).offset[0] == pytest.approx(C.PAD_DRAG_PX_PER_S * C.MAX_DT)


def test_triangle_and_triggers():
    from pyreborn3d.gamepad import BTN_TRIANGLE
    axes, buttons = _pad(l2=1.0, buttons=(BTN_TRIANGLE,))
    assert C.script_input((), axes, buttons).keys == {C.VK_F8, C.VK_NEXT}     # a press: F8 for one pass ...
    latch = C.ButtonEdges()
    assert C.script_input((), axes, buttons, edges=latch).keys == {C.VK_F8, C.VK_NEXT}
    latch.consumed()
    assert C.script_input((), axes, buttons, edges=latch).keys == {C.VK_NEXT}  # ... not while the button stays down
    axes, buttons = _pad(r2=1.0)
    assert C.script_input((), axes, buttons).keys == {C.VK_PRIOR}
    axes, buttons = _pad(r2=float("nan"), lx=float("inf"))
    assert C.script_input((), axes, buttons).keys == frozenset()


def test_chat_or_gui_focus_suppresses_everything():
    from pyreborn3d.gamepad import BTN_TRIANGLE
    axes, buttons = _pad(ly=-1.0, rx=1.0, buttons=(BTN_TRIANGLE,))
    out = C.script_input({ord("W"), C.VK_UP}, axes, buttons, 0.1, (1.0, 2.0), suppressed=True)
    assert out.keys == frozenset() and not out.right and out.offset == (1.0, 2.0)


def test_pad_is_ignored_while_scripts_do_not_drive():
    axes, buttons = _pad(ly=-1.0, rx=1.0)
    out = C.script_input((), axes, buttons, 0.1, drives=False)
    assert out.keys == frozenset() and not out.right


def test_script_walk_demo_keys():
    demo = DemoScript("script-walk", 10.0)
    assert demo.through_scripts
    assert demo.script_keys(None) == frozenset()
    assert demo.script_keys(1.0) == {C.VK_UP}
    assert demo.script_keys(5.0) == {C.VK_UP, C.VK_RIGHT}
    assert demo.script_keys(9.0) == {C.VK_UP}
    assert demo.script_keys(11.0) == frozenset()
    assert not DemoScript("walk").through_scripts


# -- the script camera: one conversion, checked against hand-computed poses -----------------------------------

def _view_of(position, pitch, roll, yaw):
    cam = space.Camera()
    assert space.apply_script_pose(cam, position, pitch, roll, yaw)
    return cam, cam.view_matrix()


def _to_view(view, point):
    return (view @ np.array([*point, 1.0]))[:3]


def test_level_pose_looks_along_plus_y():
    cam, view = _view_of((1.0, 2.0, 3.0), 0.0, 0.0, 0.0)
    assert tuple(cam.eye) == (1.0, 2.0, 3.0)
    assert _to_view(view, (1.0, 3.0, 3.0)) == pytest.approx((0.0, 0.0, -1.0))   # straight ahead
    assert _to_view(view, (2.0, 2.0, 3.0)) == pytest.approx((1.0, 0.0, 0.0))    # +x is to the right
    assert _to_view(view, (1.0, 2.0, 4.0)) == pytest.approx((0.0, 1.0, 0.0))    # +z is up


def test_yaw_turns_toward_plus_x():
    _cam, view = _view_of((0.0, 0.0, 0.0), 0.0, 0.0, math.pi / 2)
    assert _to_view(view, (1.0, 0.0, 0.0)) == pytest.approx((0.0, 0.0, -1.0))
    assert _to_view(view, (0.0, -1.0, 0.0)) == pytest.approx((1.0, 0.0, 0.0))


def test_positive_script_pitch_looks_down():
    cam, view = _view_of((0.0, 0.0, 5.0), 0.5, 0.0, 0.0)
    assert cam.pitch == pytest.approx(-0.5)                     # the camera's pitch is positive up
    ahead = (0.0, math.cos(0.5), 5.0 - math.sin(0.5))           # the script's forward vector
    assert _to_view(view, ahead) == pytest.approx((0.0, 0.0, -1.0))


def test_roll_turns_the_view_about_the_look_direction():
    from pyreborn3d.scripts.scene_overrides import euler_matrix
    _cam, view = _view_of((0.0, 0.0, 0.0), 0.2, 0.7, -1.1)
    m = np.asarray(euler_matrix(0.2, 0.7, -1.1))
    right, fwd, up = m[:, 0], m[:, 1], m[:, 2]
    assert _to_view(view, right) == pytest.approx((1.0, 0.0, 0.0))
    assert _to_view(view, up) == pytest.approx((0.0, 1.0, 0.0))
    assert _to_view(view, fwd) == pytest.approx((0.0, 0.0, -1.0))


def test_bad_pose_leaves_the_camera_alone():
    cam = space.Camera(position=(1.0, 1.0, 1.0))
    assert not space.apply_script_pose(cam, (float("nan"), 0.0, 0.0), 0.0, 0.0, 0.0)
    assert cam.position == (1.0, 1.0, 1.0)


# -- overrides in the world model -----------------------------------------------------------------------------

def _gobj(**kw):
    return GameObjectState(**kw)


def _world_with_overrides():
    w = World()
    w.overrides = SceneOverrides()
    w.apply(GhostCreated(5, 4, "GameObject", _gobj(name="ChildLink", position=(2.0, -2.0, 0.0))))
    return w


def test_override_wins_while_set_over_later_ghost_updates():
    w = _world_with_overrides()
    w.overrides.write_object(5, "position", "1 2 3")
    w.overrides.write_object(5, "eulerrotation", "0 0 1.5")
    w.overrides.write_object(5, "visible", False)
    w.apply(GhostUpdated(5, 4, "GameObject", _gobj(name="ChildLink", position=(9.0, 9.0, 9.0))))
    eff = effective_object(w.objects[5], w.overrides.object(5))
    assert eff.position == (1.0, 2.0, 3.0) and eff.visible is False and eff.overridden
    # an object's euler z 1.5 turns it counter-clockwise from above: the engine's (0, 0, 1) at -1.5 (the engine
    # turns clockwise for a positive angle), in whichever axis form
    assert space.axis_angle_matrix(eff.axis, eff.angle) == pytest.approx(space.axis_angle_matrix((0.0, 0.0, 1.0), -1.5))
    assert w.objects[5].position == (9.0, 9.0, 9.0)            # the ghost value is kept underneath


def test_no_override_means_ghost_values_and_the_drawn_pose():
    w = _world_with_overrides()
    eff = effective_object(w.objects[5], None, (7.0, 7.0, 7.0), 0.25)
    assert eff.position == (7.0, 7.0, 7.0) and eff.angle == 0.25 and not eff.overridden


def test_override_dropped_on_delete_and_never_survives_index_reuse():
    w = _world_with_overrides()
    w.overrides.write_object(5, "position", "1 2 3")
    w.apply(GhostDeleted(5))
    assert w.overrides.object(5) is None
    w.overrides.write_object(5, "position", "1 2 3")           # a stale write after the delete ...
    w.apply(GhostCreated(5, 4, "GameObject", _gobj(name="Other", position=(4.0, 4.0, 4.0))))
    assert w.overrides.object(5) is None                       # ... never reaches the new ghost
    w.overrides.write_object(5, "shape", "a.3ds")
    w.apply(GhostCreated(5, 4, "GameObject", _gobj(name="Again")))   # reuse without a delete
    assert w.overrides.object(5) is None
    assert w.overrides_dropped == 3


def test_effective_object_validates_again():
    obj = WorldObject(1, "GameObject", shape="ok.3ds", scale=(2.0, 2.0, 2.0))
    bad = SimpleNamespace(position=(float("nan"), 0.0, 0.0), euler=(float("inf"), 0.0, 0.0),
                          scale=(1e9, 0.0, 1.0), shape="../evil.3ds", visible="yes", shadow=None, shaders={})
    eff = effective_object(obj, bad)
    assert eff.position == obj.position and eff.angle == obj.angle
    assert eff.scale[0] == 1000.0 and eff.scale[1] > 0             # clamped, no zero component
    assert eff.shape == "ok.3ds" and eff.visible is None


def test_sky_and_sun_overrides_drive_the_lighting():
    ov = SceneOverrides()
    ov.write_environment("sun", "direction", "0 0 -2")
    ov.write_environment("sun", "color", "1 0.5 0.25 1")
    ov.write_environment("sun", "ambient", "0.1 0.2 0.3 1")
    ov.write_environment("sky", "fogColor", "0.4 0.5 0.6 1")
    ov.write_environment("sky", "skysolidcolor", "0.1 0.1 0.2 1")
    ov.write_environment("sky", "fogVolume1", "30 -1000 1000")
    ov.write_environment("sky", "useskytextures", False)
    env = effective_environment(None, None, ov)
    assert env.light_to == pytest.approx((0.0, 0.0, 1.0))              # light comes from -direction
    assert env.sun_rgb == (1.0, 0.5, 0.25) and env.ambient_rgb == (0.1, 0.2, 0.3)
    assert env.horizon == (0.4, 0.5, 0.6) and env.zenith == (0.1, 0.1, 0.2)
    assert env.fog_end == 30.0 and 0.0 <= env.fog_start < env.fog_end
    assert not env.sky_textures and env.lit and env.scripted


def test_default_environment_matches_the_old_constants():
    env = effective_environment(None, SunState(), None)
    assert env.ambient_rgb == (0.3, 0.3, 0.3) and env.sun_rgb == pytest.approx((0.7, 0.7, 0.7))
    n = math.sqrt(0.62 ** 2 + 0.48 ** 2 + 0.42 ** 2)
    assert env.light_to == pytest.approx((-0.62 / n, -0.48 / n, 0.42 / n))
    assert env.fog_end == pytest.approx(850.0) and env.lit and not env.scripted


# -- the built-in controller stands down while scripts drive --------------------------------------------------

class FakeSession:
    def __init__(self):
        self.world = World()
        self.world.objects[2] = WorldObject(2, "Camera", position=(0.0, 0.0, 1.0))
        self.world.class_by_ghost[2] = "Camera"
        self.world.control_index, self.world.control_class = 2, "Camera"
        self.finished = False
        self.own_sends = []
        self.script_sends = []

    def set_own_transform(self, position, yaw):
        self.own_sends.append((position, yaw))
        self.world.set_own_transform(position, (0.0, 0.0, 1.0), yaw)

    def send_script_control(self, out):
        self.script_sends.append(out.camera.version)
        return out.camera.position, (0.0, 0.0, 1.0), 0.0

    def clear_chat(self):
        pass

    def take_own_states(self):
        return []


def _out(version, drives=True, position=(1.0, 2.0, 3.0)):
    cam = CameraPose(position=position, pitch=0.2, yaw=0.5, mode="free", version=version)
    return SimpleNamespace(camera=cam, overrides=SceneOverrides(), drives_control=drives, uplink=[], ran_pass=True)


def test_controller_stands_down_and_the_script_pose_goes_out_paced():
    s = FakeSession()
    play = Play(s)
    play.input.set_move(forward=1.0)                     # held W must not move anything
    frame = play.tick(0.016, 10.0, _out(1))
    assert frame.scripted and frame.controlled and frame.mode == "script"
    assert frame.script_pose == ((1.0, 2.0, 3.0), 0.2, 0.0, 0.5)
    assert s.own_sends == [] and s.script_sends == [1]
    play.tick(0.016, 10.01, _out(2))                      # inside the link's send spacing: waits
    assert s.script_sends == [1]
    play.tick(0.016, 10.05, _out(2))
    play.tick(0.016, 10.10, _out(2))                      # same pose version: not sent again
    assert s.script_sends == [1, 2]
    assert s.own_sends == [] and play.controller is None
    assert play.input.forward == 0.0                      # released when scripts took over


def test_controller_resumes_where_the_scripts_left_the_object():
    s = FakeSession()
    play = Play(s)
    play.tick(0.016, 10.0, None)                          # built-in controller first
    assert play.controller is not None
    s.world.set_own_transform((5.0, 5.0, 5.0), (0.0, 0.0, 1.0), 0.0)
    play.tick(0.016, 10.1, _out(1, position=(5.0, 5.0, 5.0)))
    before = len(s.own_sends)
    frame = play.tick(0.016, 10.2, _out(1, drives=False))
    assert not frame.scripted and frame.mode != "script"
    assert play.controller.position == (5.0, 5.0, 5.0)
    assert len(s.own_sends) == before                     # nothing moved, nothing reported


def test_script_demo_starts_when_scripts_drive():
    s = FakeSession()
    play = Play(s, DemoScript("script-walk", 4.0))
    play.tick(0.016, 1.0, None)
    assert play.demo_script_keys(1.0) == frozenset() and not play.demo_done
    play.tick(0.016, 2.0, _out(1))
    assert play.demo_script_keys(2.5) == {C.VK_UP}
    play.tick(0.016, 6.5, _out(1))
    assert play.demo_done


# -- the session: runtime lifecycle, flags, text-channel feed -------------------------------------------------

class FakeClient:
    """The slice of pyreborn's Client the script runtimes and the session touch."""

    def __init__(self):
        t = [1_800_000_000.0]
        self.clock = Clock(source=lambda: t[0], wall_source=lambda: t[0])
        self.connected = True
        self._in_update = False
        self.gs2_bytecode = {"weapon": {}, "class": {}, "npc": {}, "gani": {}}
        self.global_flags = {"serverr.early": "1"}
        self._listeners = {}
        self.player = Player()
        self.npcs = {}

    def npc_range_filter(self):
        return lambda npc: True

    def add_listener(self, slot, fn):
        self._listeners.setdefault(slot, []).append(fn)
        return lambda: self._listeners[slot].remove(fn)

    def emit(self, slot, *args):
        for fn in list(self._listeners.get(slot, [])):
            fn(*args)

    def disconnect(self):
        self.connected = False


def test_flags_reach_the_script_scopes_and_close_detaches():
    s = Session3D("127.0.0.1", 1)
    s.client = FakeClient()
    assert s.start_scripts()
    server = s.scripts.gs1._shared["server"]
    assert server.get("serverr.early") == "1"                 # backfilled from the login
    s.client.emit("on_flag", "serverr.g3dclock", "1,2,3")
    assert server.get("serverr.g3dclock") == "1,2,3"
    s.client.emit("on_flag_del", "serverr.g3dclock")
    assert "serverr.g3dclock" not in server
    assert s.world.overrides is s.scripts.overrides
    s.close()
    assert s.scripts is None and s.world.overrides is None
    assert all(not v for v in s.client._listeners.get("on_flag", [])) or s.client._listeners["on_flag"] == []
    assert script_flags("serverr.x", "1") == [("serverr.x", "1")]


def test_text_messages_reach_the_runtime_before_the_world_trims_them():
    from reborn_protocol.link3d import LinkState, TextChannelMessage
    s = Session3D("127.0.0.1", 1, udp_only=True)
    assert s.start_scripts()
    seen = []
    s.scripts.on_text_message = lambda ev: seen.append(len(ev.message.data))
    big = TextChannelMessage(TextMessage("", "weaponscript", "-W", b"x" * 4000))
    s.link = SimpleNamespace(state=LinkState.CONNECTED, drain_events=lambda: [big], ghosts={}, control_index=-1)
    s.transport = SimpleNamespace(step=lambda now=None: None, close=lambda: None)
    s.step()
    assert seen == [4000]                                      # untrimmed
    assert len(s.world.text_messages[-1].data) < 4000          # the world keeps the trimmed copy
    s.close()


def test_step_scripts_queues_shapes_and_counts_state_lines():
    from pyreborn3d.scripts.host3d import UplinkLine
    s = Session3D("127.0.0.1", 1, udp_only=True)
    ov = SceneOverrides()
    ov.write_object(3, "shape", "ca662fdf.3ds")
    ov.write_object(4, "shape", "../bad.3ds")
    line = UplinkLine("sendtext", ("-G3D/Player", "g3dplayer", "state", "1,2,3"), False)
    out = SimpleNamespace(overrides=ov, uplink=[line], camera=None, drives_control=False)
    s.scripts = SimpleNamespace(step=lambda now, dt, snap: out, close=lambda: None)
    assert s.step_scripts(0.0, 0.016, None) is out
    assert s.assets_wanted == ["ca662fdf.3ds"]
    assert (s.uplink_lines, s.state_lines, s.uplink_undelivered) == (1, 1, 1)


def test_no_scripts_switch_and_hud_line():
    from pyreborn3d import app
    assert app.build_parser().parse_args(["--port", "1", "--no-scripts"]).no_scripts
    args = app.build_parser().parse_args(["--port", "1"])
    assert not args.no_scripts and not args.server_shaders
    s = Session3D("127.0.0.1", 1, udp_only=True)
    assert app.script_status(s) == "scripts off"
    s.start_scripts()
    from pyreborn3d.play import Frame
    assert app.script_status(s, Frame(scripted=True)) == "scripts 0 loaded   scripts drive control"
    assert app.script_status(s, Frame()) == "scripts 0 loaded   scripts not driving"
    s.close()


# -- GL: overlay upload decisions and server shaders (offscreen, skip without EGL) ----------------------------

def _egl_context():
    moderngl = pytest.importorskip("moderngl")
    pytest.importorskip("pygame")
    try:
        return moderngl.create_standalone_context(backend="egl", require=330)
    except Exception as exc:
        pytest.skip("no EGL context: %s" % exc)


def test_overlay_uploads_only_when_changed_and_visible():
    from pyreborn3d.render.renderer import Renderer
    from pyreborn3d.scripts.overlay import OverlayFrame
    ctx = _egl_context()
    r = Renderer(ctx)
    size = (4, 2)
    pixels = b"\x10\x20\x30\x40" * 8
    assert not r.update_overlay(OverlayFrame(False, False), size) and not r.overlay_visible
    assert r.update_overlay(OverlayFrame(True, True, pixels), size) and r.overlay_uploads == 1
    assert not r.update_overlay(OverlayFrame(False, True), size) and r.overlay_visible   # unchanged: kept
    assert r.overlay_uploads == 1
    assert not r.update_overlay(OverlayFrame(True, True, pixels[:-4]), size)              # wrong size
    assert not r.overlay_visible and r.overlay_uploads == 1
    assert r.update_overlay(OverlayFrame(True, True, b"\x00" * 4 * 6), (3, 2)) and r.overlay_uploads == 2
    assert not r.update_overlay(OverlayFrame(True, False, b""), (3, 2)) and not r.overlay_visible
    r.release()


# Shaders written for this test in the legacy dialect the scripts use: the pixel stage paints magenta, so a
# server-program draw is visible as such.
_VS = "varying vec2 uv; void main() { uv = gl_MultiTexCoord0.xy; gl_Position = ftransform(); }"
_PS = "varying vec2 uv; void main() { gl_FragColor = vec4(1.0, 0.0, 1.0, 1.0); }"
_PS_REFUSED = "#define X 1\nvoid main() { gl_FragColor = vec4(1.0); }"


def _shader_scene(ctx, server_shaders, pixel_source):
    from pyreborn3d.render.gpu_assets import ShapePart
    from pyreborn3d.render.renderer import OffscreenTarget, Renderer
    r = Renderer(ctx, server_shaders=server_shaders)
    quad = np.array([[-1, 0, -1], [1, 0, -1], [1, 0, 1], [-1, 0, 1]], dtype=np.float32) * 0.5
    part = ShapePart(ctx, r.shape_prog, quad, np.tile([0.0, -1.0, 0.0], (4, 1)).astype(np.float32),
                     np.array([[0, 0], [1, 0], [1, 1], [0, 1]], dtype=np.float32),
                     np.array([0, 1, 2, 0, 2, 3], dtype=np.uint32), (0.2, 0.6, 0.2), "")
    r.gpu.shape = lambda name: SimpleNamespace(parts=[part]) if name == "quad.3ds" else None
    world = World()
    world.overrides = SceneOverrides()
    world.objects[1] = WorldObject(1, "GameObject", name="Q", shape="quad.3ds", position=(0.0, 0.0, 0.0))
    world.class_by_ghost[1] = "GameObject"
    world.overrides.write_object(1, "scale", "1.5 1 1")       # a pose index in scale.x
    world.overrides.write_object(1, "vertexshader", _VS)
    world.overrides.write_object(1, "pixelshader", pixel_source)
    cam = space.Camera(position=(0.0, -3.0, 0.0))
    size = (64, 64)
    target = OffscreenTarget(ctx, size)
    for _ in range(2):                                         # the first frame may only compile
        r.render(world, cam, size, target.draw_target)
    px = np.frombuffer(target.read_rgb(), dtype=np.uint8).reshape(size[1], size[0], 3)[::-1]
    return r, px, part


def test_server_program_draws_when_on():
    ctx = _egl_context()
    r, px, part = _shader_scene(ctx, True, _PS)
    centre = px[32, 32].astype(int)
    assert r.server_draws == 1 and r.pose_scales_ignored == 0
    assert centre[0] > 200 and centre[1] < 40 and centre[2] > 200               # magenta: the server program
    assert "on: 1 compiled, 0 refused" in r.shader_status
    part.release()
    r.release()
    assert r.shader_cache is None


@pytest.mark.parametrize("on, pixel_source", [(False, _PS), (True, _PS_REFUSED)])
def test_native_path_with_unit_scale_x_when_off_or_refused(on, pixel_source):
    ctx = _egl_context()
    r, px, part = _shader_scene(ctx, on, pixel_source)
    centre = px[32, 32].astype(int)
    assert r.server_draws == 0 and r.pose_scales_ignored == 1
    assert not (centre[0] > 200 and centre[1] < 40 and centre[2] > 200)
    assert r.shader_status == ("server shaders off" if not on else
                               "server shaders on: 0 compiled, 1 refused, 0 objects drawn")
    # scale.x drawn as 1: the quad, 1 unit wide at 3 units with a 90 degree view (6 units across 64 px), is
    # about 11 px wide; stretched by the pose scale 1.5 it would be 16
    row = px[32]
    lit = np.nonzero(row.astype(int).sum(axis=1) != row[0].astype(int).sum())[0]
    width = lit.max() - lit.min() + 1 if len(lit) else 0
    assert 9 <= width <= 13, width
    part.release()
    r.release()
