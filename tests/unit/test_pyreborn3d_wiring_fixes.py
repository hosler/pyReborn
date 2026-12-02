"""Regression tests for the review findings on the 3D client's script wiring (one test group per finding)."""
import math
import os
import sys
import time
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '../..'))
sys.path.insert(0, os.path.dirname(__file__))

import pytest  # noqa: E402

from pyreborn.clock import Clock  # noqa: E402,F401
from pyreborn3d import controls as C  # noqa: E402
from pyreborn3d.play import Play  # noqa: E402
from pyreborn3d.scripts.scene_overrides import CameraPose, SceneOverrides  # noqa: E402
from pyreborn3d.world import World, WorldObject, effective_object  # noqa: E402

np = pytest.importorskip("numpy")
from pyreborn3d.render import space  # noqa: E402


# -- 1. overrides resolved once per version, and only what the visibility cut needs first ------------------------

def _big_world(n=4096):
    w = World()
    w.overrides = SceneOverrides()
    for i in range(1, n + 1):
        w.objects[i] = WorldObject(i, "GameObject", name="o%d" % i, shape="a.3ds", position=(float(i), 0.0, 0.0))
        w.class_by_ghost[i] = "GameObject"
        w.overrides.write_object(i, "position", "%d 5 1" % i)
        w.overrides.write_object(i, "eulerrotation", "0.1 0.2 %f" % (i * 0.001))
        w.overrides.write_object(i, "scale", "1 1 1")
    return w


def test_override_resolution_is_cached_per_version(monkeypatch):
    from pyreborn3d.scripts import scene_overrides as so
    w = _big_world(50)
    calls = []
    real = so.euler_to_axis_angle
    monkeypatch.setattr(so, "euler_to_axis_angle", lambda *a: calls.append(a) or real(*a))
    for _ in range(3):
        for i, o in w.objects.items():
            effective_object(o, w.overrides.object(i))
    assert len(calls) == 50                       # once per override, not once per frame
    w.overrides.write_object(7, "eulerrotation", "0 0 1.25")
    eff = effective_object(w.objects[7], w.overrides.object(7))
    assert len(calls) == 51                       # a new version resolves again
    # an object's euler z turns counter-clockwise: the engine's (0, 0, 1) at -1.25 (scene_overrides docstring)
    assert space.axis_angle_matrix(eff.axis, eff.angle) == pytest.approx(
        space.axis_angle_matrix((0.0, 0.0, 1.0), -1.25))


def test_cut_resolves_4096_overridden_objects_under_10ms():
    from pyreborn3d.render.renderer import select_visible
    w = _big_world()
    eye = np.array([0.0, 0.0, 0.0])
    args = (list(w.objects.values()), {}, w.overrides.objects, -1, eye, 1024)
    cold = time.perf_counter()
    first = select_visible(*args, max_distance=1e9)     # this test is about the cap, not the distance cut
    cold = time.perf_counter() - cold
    best = 1e9
    for _ in range(5):
        t = time.perf_counter()
        again = select_visible(*args, max_distance=1e9)
        best = min(best, time.perf_counter() - t)
    print("cold %.1f ms, warm %.1f ms" % (cold * 1e3, best * 1e3))
    assert [o.index for o in again] == [o.index for o in first] and len(first) == 1024
    assert best < 0.010


def test_cut_honours_visible_hide_and_overridden_position():
    from pyreborn3d.render.renderer import select_visible
    w = World()
    w.overrides = SceneOverrides()
    for i, x in ((1, 1.0), (2, 2.0), (3, 3.0), (4, 4.0)):
        w.objects[i] = WorldObject(i, "GameObject", position=(x, 0.0, 0.0))
    w.objects[5] = WorldObject(5, "Camera", position=(0.5, 0.0, 0.0))
    w.overrides.write_object(1, "position", "10 0 0")
    w.overrides.write_object(2, "visible", False)
    w.objects[3].flags = 1                         # FLAG_HIDDEN ...
    w.overrides.write_object(3, "visible", True)   # ... until a script says visible
    out = select_visible(list(w.objects.values()), {4: ((0.25, 0.0, 0.0), 0.0)}, w.overrides.objects, -1,
                         np.array([0.0, 0.0, 0.0]), 10)
    assert [o.index for o in out] == [4, 3, 1]
    out = select_visible(list(w.objects.values()), {}, w.overrides.objects, 4, np.array([0.0, 0.0, 0.0]), 2)
    assert [o.index for o in out] == [3, 1]


# -- 2. polled movement stands down while a text entry has the keyboard ------------------------------------------

def test_polled_movement_is_zeroed_while_a_text_entry_has_the_keyboard():
    from pyreborn3d.app import apply_polled_keys
    inp = C.InputState()
    held = lambda *names: True  # noqa: E731
    apply_polled_keys(inp, held, text_focus=False)
    assert inp.forward == 0.0 and inp.strafe == 0.0 and inp.run and inp.jump      # opposite keys cancel
    apply_polled_keys(inp, lambda *names: "W" in names, text_focus=False)
    assert inp.forward == 1.0
    apply_polled_keys(inp, held, text_focus=True)
    assert (inp.forward, inp.strafe, inp.turn, inp.look_keys, inp.vertical) == (0.0, 0.0, 0.0, 0.0, 0.0)
    assert not inp.jump and not inp.run


# -- 3. Triangle is F8 for one script pass, on the rising edge -------------------------------------------------

def _tri(down):
    from pyreborn3d.gamepad import BTN_TRIANGLE
    pressed = [0] * 15
    pressed[BTN_TRIANGLE] = 1 if down else 0
    return ((0.0,) * 4 + (-1.0, -1.0)), tuple(pressed)


def test_triangle_is_f8_once_per_press_until_a_pass_has_seen_it():
    latch = C.ButtonEdges()
    axes, down = _tri(True)
    assert C.VK_F8 in C.script_input((), axes, down, edges=latch).keys
    # no script pass ran yet: still presented (a pass must see it exactly once) ...
    assert C.VK_F8 in C.script_input((), axes, down, edges=latch).keys
    latch.consumed()                                 # ... a pass ran
    for _ in range(5):                               # held for many frames: nothing more
        assert C.VK_F8 not in C.script_input((), axes, down, edges=latch).keys
    axes, up = _tri(False)
    assert C.VK_F8 not in C.script_input((), axes, up, edges=latch).keys
    axes, down = _tri(True)
    assert C.VK_F8 in C.script_input((), axes, down, edges=latch).keys     # a new press toggles again


def test_the_keyboard_f8_stays_a_held_key():
    assert C.script_input({C.VK_F8}, edges=C.ButtonEdges()).keys == {C.VK_F8}


def test_step_scripts_consumes_the_edge_when_a_pass_ran():
    from pyreborn3d.app import step_scripts
    seen = []

    class Sess:
        scripts = object()

        def step_scripts(self, now, dt, snap):
            seen.append(C.VK_F8 in snap.keys)
            return SimpleNamespace(ran_pass=len(seen) != 1)       # the first step runs no pass

    play = SimpleNamespace(script_driving=True, script_edges=C.ButtonEdges())
    guard = SimpleNamespace(call=lambda _n, fn, args, default: fn(*args))
    axes, down = _tri(True)
    pad = SimpleNamespace(axes=axes, buttons=down)
    for k in range(4):
        step_scripts(guard, Sess(), play, float(k), 0.016, (), (0.0, 0.0), (10, 10), pad=pad)
    assert seen == [True, True, False, False]


# -- 5. hand-back: grace after a failed step, view seated ------------------------------------------------------

class _Session:
    def __init__(self):
        self.world = World()
        self.world.objects[2] = WorldObject(2, "GameObject", position=(0.0, 0.0, 1.0))
        self.world.class_by_ghost[2] = "GameObject"
        self.world.control_index, self.world.control_class = 2, "GameObject"
        self.finished = False
        self.script_sends = []
        self.own_sends = []

    def set_own_transform(self, position, yaw):
        self.own_sends.append((position, yaw))

    def send_script_control(self, out):
        self.script_sends.append(1)
        return (1.0, 2.0, 3.0), (0.0, 0.0, 1.0), 0.0

    def clear_chat(self):
        pass

    def take_own_states(self):
        return []


def _out(version=1, drives=True, ov=None, pitch=0.2, yaw=0.5):
    cam = CameraPose(position=(1.0, 2.0, 3.0), pitch=pitch, yaw=yaw, mode="free", version=version)
    store = ov or SceneOverrides()
    return SimpleNamespace(camera=cam, overrides=store, drives_control=drives, uplink=[], ran_pass=True)


def test_one_failed_step_keeps_script_control_for_a_grace_period():
    play = Play(_Session())
    f = play.tick(0.016, 10.0, _out())
    assert f.scripted
    f = play.tick(0.016, 10.1, None)                        # the guarded step returned nothing
    assert f.scripted and f.script_pose is not None         # no flicker to the built-in controller
    f = play.tick(0.016, 10.2, _out())
    assert f.scripted
    f = play.tick(0.016, 12.0, None)                        # a long failure: control is handed back
    assert not f.scripted
    f = play.tick(0.016, 12.1, None)
    assert not f.scripted


def test_hand_back_seats_yaw_and_pitch():
    play = Play(_Session())
    play.tick(0.016, 10.0, None)                            # builds the controller
    play.tick(0.016, 10.1, _out(pitch=0.3, yaw=2.0))
    f = play.tick(0.016, 10.2, _out(drives=False, pitch=0.3, yaw=2.0))
    assert not f.scripted
    ctl = play.controller
    assert ctl.yaw == pytest.approx(2.0)
    assert ctl.pitch == pytest.approx(-0.3)                 # script pitch is positive down, the controller's up


# -- 6. a script-written position of a GameObject control object is reported without a camera commit -------------

def test_override_change_without_a_camera_commit_is_sent():
    s = _Session()
    play = Play(s)
    store = SceneOverrides()
    out = _out(version=1, ov=store)
    play.tick(0.016, 10.0, out)
    assert s.script_sends == [1]
    play.tick(0.016, 10.1, out)                             # nothing changed
    assert len(s.script_sends) == 1
    store.write_object(2, "position", "4 5 6")              # camera version unchanged
    play.tick(0.016, 10.2, out)
    assert len(s.script_sends) == 2
    store.write_object(3, "position", "4 5 6")              # another object: not ours
    play.tick(0.016, 10.3, out)
    assert len(s.script_sends) == 2


# -- 7. run_window releases the window and the asset worker when the script UI fails ---------------------------

def test_run_window_cleans_up_when_the_script_ui_fails(monkeypatch):
    from unittest import mock
    from pyreborn3d import app
    fake_glfw = mock.MagicMock()
    fake_glfw.init.return_value = True
    fake_glfw.get_cursor_pos.return_value = (0.0, 0.0)
    monkeypatch.setitem(sys.modules, "glfw", fake_glfw)
    renderer = mock.MagicMock()
    fake_moderngl = mock.MagicMock()
    monkeypatch.setitem(sys.modules, "moderngl", fake_moderngl)
    monkeypatch.setattr("pyreborn3d.render.renderer.Renderer", lambda *a, **k: renderer)
    monkeypatch.setattr(app, "make_asset_store", lambda args: object())
    monkeypatch.setattr(app, "attach_textures", lambda r, s: None)

    class Boom:
        def __init__(self, *a, **k):
            raise RuntimeError("ui failed")
    monkeypatch.setattr(app, "WindowScriptUI", Boom)
    args = app.build_parser().parse_args(["--port", "1", "--no-gamepad", "--demo", "walk"])
    session = SimpleNamespace(scripts=object(), finished=False)
    with pytest.raises(RuntimeError):
        app.run_window(args, session)
    renderer.release.assert_called_once()
    fake_glfw.destroy_window.assert_called_once()


# -- 8. a script pitch beyond 89 degrees is not clamped ---------------------------------------------------------

@pytest.mark.parametrize("pitch, yaw", [(2.0, 0.0), (-2.0, 0.7), (math.pi / 2, 0.4), (-math.pi / 2, 0.4),
                                        (1.6, -1.0), (3.0, 0.2)])
def test_script_pitch_beyond_the_clamp_gives_the_scripts_view(pitch, yaw):
    from pyreborn3d.scripts.scene_overrides import euler_matrix
    cam = space.Camera()
    assert space.apply_script_pose(cam, (0.0, 0.0, 0.0), pitch, 0.0, yaw)
    right, fwd, up = (np.asarray(euler_matrix(pitch, 0.0, yaw))[:, k] for k in range(3))
    view = cam.view_matrix()
    assert np.isfinite(view).all()
    assert np.asarray(cam.forward) == pytest.approx(fwd, abs=1e-9)
    assert (view @ np.array([*fwd, 1.0]))[:3] == pytest.approx((0.0, 0.0, -1.0), abs=1e-9)
    assert (view @ np.array([*up, 1.0]))[:3] == pytest.approx((0.0, 1.0, 0.0), abs=1e-9)
    assert (view @ np.array([*right, 1.0]))[:3] == pytest.approx((1.0, 0.0, 0.0), abs=1e-9)


# -- 9. Esc and Ctrl+Q -------------------------------------------------------------------------------------------

def test_esc_with_scripts_never_quits_and_releases_the_mouse():
    from pyreborn3d.app import esc_action
    assert esc_action(scripts=True, captured=True) == "release"
    assert esc_action(scripts=True, captured=False) == "none"
    assert esc_action(scripts=False, captured=True) == "release"
    assert esc_action(scripts=False, captured=False) == "quit"


def test_ctrl_q_quits_and_the_hint_says_so_with_scripts():
    from pyreborn3d.app import hud_lines, is_quit_chord
    assert is_quit_chord(81, 2, 81, 2) and not is_quit_chord(81, 0, 81, 2) and not is_quit_chord(80, 2, 81, 2)
    s = SimpleNamespace(world=World(), link_state=None, finished=False, scripts=object(), scripts_loaded=1,
                        scripts_error="")
    lines = hud_lines(s, space.Camera(), 60.0, None)
    assert "Ctrl+Q" in lines[-1]
    s.scripts = None
    assert "Ctrl+Q" not in hud_lines(s, space.Camera(), 60.0, None)[-1]


# -- 4. one program per shader shape, recompiled at most twice a second -------------------------------------------

def _fakes():
    import test_pyreborn3d_server_shaders as T
    return T


def _slots(clock, **kw):
    from pyreborn3d.render import server_shaders as S
    from pyreborn3d.render.object_shaders import ObjectShaders
    T = _fakes()
    ctx = T.FakeCtx()
    cache = S.ShaderCache(ctx, max_programs=8, compiles_per_frame=1, clock=clock)
    return ObjectShaders(cache, clock=clock, **kw), cache, ctx


def _override(T, ps):
    from pyreborn3d.scripts.scene_overrides import ObjectOverride, shader_hash, shader_shape_hash
    ov = ObjectOverride()
    ov.shaders = {"vertexshader": T.POSE_VS, "pixelshader": ps}
    ov.shader_hashes = {k: shader_hash(v) for k, v in ov.shaders.items()}
    ov.shader_shapes = {k: shader_shape_hash(v) for k, v in ov.shaders.items()}
    return ov


def test_changing_numbers_recompile_at_most_twice_a_second_and_never_draw_natively():
    from pyreborn3d.render import server_shaders as S
    T = _fakes()
    now = [0.0]
    slots, cache, ctx = _slots(lambda: now[0])
    drawn = []
    for frame in range(60):
        now[0] = frame / 60.0
        cache.begin_frame()
        ov = _override(T, T.light_ps(sun="0.%03d, 0.5, 0.5" % frame))
        drawn.append(slots.program(7, ov))
    assert isinstance(drawn[0], S.ServerProgram)
    assert all(isinstance(p, S.ServerProgram) for p in drawn)      # never native after the first program
    assert ctx.calls <= 3, ctx.calls                               # 60 frames = one second: at most about 2
    assert cache.stats["evicted"] == 0 and not cache.refusals


def test_a_second_object_with_new_text_keeps_its_program_and_the_budget_is_global():
    T = _fakes()
    now = [0.0]
    slots, cache, ctx = _slots(lambda: now[0], per_second=3)
    for k in range(60):
        now[0] = k / 60.0
        cache.begin_frame()
        for index in (1, 2, 3, 4):
            ov = _override(T, T.light_ps(sun="0.%03d, 0.%d, 0.5" % (k, index)))
            if index == 3:
                ov.shader_shapes = dict(ov.shader_shapes, pixelshader="other-shape-%d" % index)
            slots.program(index, ov)
    assert ctx.calls <= 3 + 1


def test_refused_text_is_remembered_but_not_retried_every_frame():
    from pyreborn3d.render import server_shaders as S
    T = _fakes()
    now = [0.0]
    slots, cache, ctx = _slots(lambda: now[0])
    good = None
    for frame in range(120):
        now[0] = frame / 60.0
        cache.begin_frame()
        ps = T.light_ps(sun="0.%03d, 0.5, 0.5" % frame) if frame < 10 else \
            "#define X %d\nvoid main() { gl_FragColor = vec4(1.0); }" % frame
        got = slots.program(5, _override(T, ps))
        good = got if isinstance(got, S.ServerProgram) and good is None else good
    assert good is not None
    # every refused text is remembered (never compiled again), and only the texts actually tried: at most
    # one per object every half second
    assert len(cache.refusals) == cache.stats["refused"] <= 5


def test_the_old_program_is_released_only_at_the_next_frame():
    T = _fakes()
    cache_mod = __import__("pyreborn3d.render.server_shaders", fromlist=["ShaderCache"])
    ctx = T.FakeCtx()
    cache = cache_mod.ShaderCache(ctx, max_programs=1, compiles_per_frame=4)
    first = cache.get_keyed("a", T.POSE_VS, T.light_ps(sun="0.1, 0.5, 0.5"))
    assert isinstance(first, cache_mod.ServerProgram)
    second = cache.get_keyed("b", T.POSE_VS, T.light_ps(sun="0.2, 0.5, 0.5"))
    assert isinstance(second, cache_mod.ServerProgram)
    assert not ctx.programs[0].released                    # still drawable in this frame
    assert cache.peek("b") is second and cache.peek("a") is None
    cache.begin_frame()
    assert ctx.programs[0].released and not ctx.programs[1].released
    cache.release()
    assert all(p.released for p in ctx.programs)


def test_keyed_compiles_obey_the_per_second_budget():
    T = _fakes()
    cache_mod = __import__("pyreborn3d.render.server_shaders", fromlist=["ShaderCache"])
    now = [0.0]
    cache = cache_mod.ShaderCache(T.FakeCtx(), compiles_per_frame=100, compiles_per_second=2,
                                  clock=lambda: now[0])
    results = [cache.get_keyed("k%d" % i, T.POSE_VS, T.light_ps(sun="0.%d, 0.5, 0.5" % i)) for i in range(4)]
    assert [r is None for r in results] == [False, False, True, True]
    now[0] = 1.5
    assert cache.get_keyed("k9", T.POSE_VS, T.light_ps(sun="0.9, 0.5, 0.5")) is not None


def _egl():
    moderngl = pytest.importorskip("moderngl")
    pytest.importorskip("pygame")
    try:
        return moderngl.create_standalone_context(backend="egl", require=330)
    except Exception as exc:
        pytest.skip("no EGL context: %s" % exc)


def test_renderer_draws_a_changing_shader_with_the_server_program_every_frame(monkeypatch):
    from test_pyreborn3d_wiring import _shader_scene, _VS
    from pyreborn3d.render import server_shaders as S
    ctx = _egl()
    monkeypatch.setattr(S, "pair_key", lambda *a: (_ for _ in ()).throw(AssertionError("hashed per frame")))
    r, _px, part = _shader_scene(ctx, True, "varying vec2 uv; void main() { gl_FragColor = vec4(1.0, 0.0, 1.0, 1.0); }")
    world_obj = 1
    from pyreborn3d.render.renderer import OffscreenTarget
    import test_pyreborn3d_wiring as W
    world = W.World()
    world.overrides = W.SceneOverrides()
    world.objects[world_obj] = W.WorldObject(world_obj, "GameObject", name="Q", shape="quad.3ds")
    world.class_by_ghost[world_obj] = "GameObject"
    world.overrides.write_object(world_obj, "scale", "1.5 1 1")
    world.overrides.write_object(world_obj, "vertexshader", _VS)
    cam = space.Camera(position=(0.0, -3.0, 0.0))
    target = OffscreenTarget(ctx, (32, 32))
    before = r.shader_cache.stats["compiled"]
    native = 0
    for frame in range(60):
        world.overrides.write_object(world_obj, "pixelshader",
                                     "varying vec2 uv; void main() { gl_FragColor = vec4(%.3f, 0.0, 1.0, 1.0); }"
                                     % (frame / 100.0))
        r.render(world, cam, (32, 32), target.draw_target)
        if r.server_draws == 0:
            native += 1
    compiled = r.shader_cache.stats["compiled"] - before
    print("compiled in 60 frames:", compiled, "native frames after the first program:", native)
    assert native == 0
    assert compiled <= 3
    part.release()
    r.release()


# -- 5. one script stage alone: the other is the client's default ------------------------------------------------

def _single(T, member, text):
    from pyreborn3d.scripts.scene_overrides import ObjectOverride, shader_hash, shader_shape_hash
    ov = ObjectOverride()
    ov.shaders = {member: text}
    ov.shader_hashes = {member: shader_hash(text)}
    ov.shader_shapes = {member: shader_shape_hash(text)}
    return ov


def test_a_single_stage_override_gets_a_program_and_keeps_it():
    from pyreborn3d.render import server_shaders as S
    T = _fakes()
    now = [0.0]
    slots, cache, ctx = _slots(lambda: now[0])
    vertex_only = _single(T, "vertexshader", T.POSE_VS)
    first = slots.program(1, vertex_only)
    assert isinstance(first, S.ServerProgram), first
    pixel_only = _single(T, "pixelshader", T.light_ps())
    cache.begin_frame()
    assert isinstance(slots.program(2, pixel_only), S.ServerProgram)
    for frame in range(10):
        now[0] += 0.1
        cache.begin_frame()
        assert slots.program(1, vertex_only) is first
    assert ctx.calls == 2
    # a blank other stage is no stage
    blank = _single(T, "vertexshader", T.POSE_VS)
    blank.shaders["pixelshader"] = "   "
    cache.begin_frame()
    assert slots.program(3, blank) is first and ctx.calls == 2
    # neither stage: the native draw, no slot
    assert slots.program(4, _single(T, "pixelshader", "")) is None and 4 not in slots.slots


def test_the_hud_says_when_server_shading_turned_itself_off():
    from types import SimpleNamespace
    from pyreborn3d.render import server_shaders as S
    from pyreborn3d.render.renderer import Renderer
    T = _fakes()
    cache = S.ShaderCache(T.FakeCtx())
    view = SimpleNamespace(shader_cache=cache, server_draws=0)
    assert "server shaders on" in Renderer.shader_status.fget(view)
    cache.disable("3 shader pairs were slow to compile")
    line = Renderer.shader_status.fget(view)
    assert "off for this session" in line and "slow to compile" in line


def test_renderer_draws_vertex_only_and_pixel_only_objects():
    from test_pyreborn3d_wiring import _shader_scene, _PS
    from pyreborn3d.render.renderer import OffscreenTarget
    ctx = _egl()
    r, px, part = _shader_scene(ctx, True, "")                 # the vertex shader alone
    assert r.server_draws == 1 and r.pose_scales_ignored == 0, r.shader_status
    assert px[32, 32].max() > 0                                # the default stage drew the material colour
    part.release()
    r.release()
    r, px, part = _shader_scene(ctx, True, _PS)
    import test_pyreborn3d_wiring as W
    world = W.World()
    world.overrides = W.SceneOverrides()
    world.objects[1] = W.WorldObject(1, "GameObject", name="Q", shape="quad.3ds", position=(0.0, 0.0, 0.0))
    world.class_by_ghost[1] = "GameObject"
    world.overrides.write_object(1, "pixelshader", _PS.replace("varying vec2 uv; ", ""))   # the pixel shader alone
    target = OffscreenTarget(ctx, (64, 64))
    for _ in range(2):
        r.render(world, space.Camera(position=(0.0, -3.0, 0.0)), (64, 64), target.draw_target)
    assert r.server_draws == 1, r.shader_status
    part.release()
    r.release()


def test_the_rendered_field_of_view_goes_to_the_link_once_per_change():
    from types import SimpleNamespace

    from pyreborn3d import Session3D

    given = []
    session = Session3D("127.0.0.1", 1, udp_only=True)
    assert session.report_field_of_view(90.0) is False          # no link yet
    session.link = SimpleNamespace(set_field_of_view=lambda v: given.append(v) or True)
    assert session.report_field_of_view(90.0) and given == [90]
    assert not session.report_field_of_view(90.2) and given == [90]      # the same whole degree: nothing new
    assert session.report_field_of_view(60.0) and given == [90, 60]
    assert session.report_field_of_view(1e9) and given[-1] == 179        # clamped here as well
    for bad in (float("nan"), float("inf"), None, True, "60"):
        assert not session.report_field_of_view(bad)
    session.link = SimpleNamespace(set_field_of_view=lambda v: False)    # a link that refuses: retried next frame
    session._reported_fov = None
    assert not session.report_field_of_view(70.0) and session._reported_fov is None
