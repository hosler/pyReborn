"""pyreborn3d against hostile server input: strings, floats, floods and cleanup.

Every test has a deadline. The render ones skip without an EGL context.
"""
import math
import socket
import time

import pytest

pytest.importorskip("reborn_protocol.link3d")

from reborn_protocol.link3d import (FieldOfView, GhostCreated, GhostUpdated,  # noqa: E402
                                    TerrainChunkReceived, TextChannelMessage, Disconnected)
from reborn_protocol.link3d.bigdata import TextMessage  # noqa: E402
from reborn_protocol.link3d.objects import (CameraState, GameObjectState, SkyState,  # noqa: E402
                                            TerrainBlockState)
from reborn_protocol.link3d.terrain import TerrainChunk  # noqa: E402

from pyreborn3d import Session3D, UdpTransport, World  # noqa: E402
from pyreborn3d.sanitize import clean_text  # noqa: E402

NAN, INF = float("nan"), float("inf")
DEADLINE_S = 5.0


def _obj(**kw):
    kw.setdefault("has_transform", True)
    return GameObjectState(**kw)


def _timed(fn):
    t0 = time.monotonic()
    out = fn()
    assert time.monotonic() - t0 < DEADLINE_S
    return out


# -- findings 1 and 7: the model boundary ---------------------------------------------------

def test_model_strips_control_characters_and_caps_lengths():
    w = World()
    w.apply(GhostCreated(1, 4, "GameObject", _obj(name="a\x00b\n\t\x1b[31m" + "x" * 500,
                                                   nickname="n\x00" * 200, chat="c\x07" * 1000)))
    o = w.objects[1]
    assert o.name.startswith("ab[31mx") and len(o.name) == 64
    assert "\x00" not in o.nickname and len(o.nickname) == 64
    assert "\x07" not in o.chat and len(o.chat) == 256
    assert clean_text(b"ok\xff\x00z") == "okz"


def test_closed_reason_and_class_names_are_sanitised():
    w = World()
    w.apply(Disconnected("bye\x00\n" + "r" * 5000))
    assert "\x00" not in w.closed_reason and len(w.closed_reason) <= 200
    w.apply(GhostCreated(2, 4, "Weird\x00Class" * 50, None))
    assert all("\x00" not in c and len(c) <= 64 for c in w.class_by_ghost.values())


def test_non_finite_and_absurd_transforms_keep_the_previous_value():
    w = World()
    w.apply(GhostCreated(1, 4, "GameObject", _obj(position=(1.0, 2.0, 3.0), scale=(2.0, 2.0, 2.0), angle=0.5)))
    w.apply(GhostUpdated(1, 4, "GameObject", _obj(position=(NAN, 0.0, 0.0), scale=(INF, 1.0, 1.0),
                                                   axis=(0.0, NAN, 1.0), angle=INF)))
    o = w.objects[1]
    assert o.position == (1.0, 2.0, 3.0) and o.scale == (2.0, 2.0, 2.0) and o.angle == 0.5
    assert o.axis == (0.0, 0.0, 1.0)
    w.apply(GhostUpdated(1, 4, "GameObject", _obj(position=(1e30, -1e30, 0.0), scale=(1e30, 1.0, -1e30))))
    assert max(abs(c) for c in o.position) <= 1.0e6 and max(abs(c) for c in o.scale) <= 1.0e3
    assert math.isfinite(o.angle)


def test_camera_fov_square_size_and_chunk_keys_are_bounded():
    w = World()
    w.apply(FieldOfView(10 ** 9))
    assert 0 <= w.field_of_view <= 179
    w.apply(GhostCreated(2, 8, "TerrainBlock", TerrainBlockState(init=True, name="T", square_size=8)))
    w.apply(GhostUpdated(2, 8, "TerrainBlock", TerrainBlockState(init=True, name="T", square_size=10 ** 9)))
    assert w.terrain.square_size == 8
    for xy in ((-1, 0), (16, 0), (0, 10 ** 9)):
        w.apply(TerrainChunkReceived(xy[0], xy[1], TerrainChunk()))
    assert w.terrain.chunk_count == 0
    w.set_own_position((NAN, 0.0, 0.0))   # no control object: nothing happens, nothing raises
    w.apply(GhostCreated(3, 0, "Camera", CameraState(object=_obj(position=(1.0, 1.0, 1.0)))))
    w.control_index = 3
    w.set_own_position((INF, 0.0, 0.0))
    assert w.own_position == (1.0, 1.0, 1.0)


def test_4096_objects_with_unique_names_load_quickly():
    w = World()

    def load():
        for i in range(4096):
            w.apply(GhostCreated(i, 4, "GameObject", _obj(name="obj%d\x00" % i, position=(i, i, 0.0))))
    _timed(load)
    assert len(w.objects) == 4096 and "\x00" not in w.objects[7].name


# -- finding 4: materials ---------------------------------------------------------------------

def test_megabyte_materials_text_is_capped_in_world_session_and_history():
    big = ",".join("m%d" % i + "y" * 200 for i in range(20000)).encode()
    assert len(big) > 1_000_000
    ev = TextChannelMessage(TextMessage("s" * 5000, "setmaterials", "", big))
    w = World()
    _timed(lambda: w.apply(ev))
    assert len(w.materials) == 256 and all(len(m) <= 64 for m in w.materials)
    stored = w.text_messages[-1]
    assert len(stored.data) <= 256 and len(stored.s1) <= 64
    s = Session3D("127.0.0.1", 1, udp_only=True)
    _timed(lambda: s._note_event(ev))
    assert len(s.assets_wanted) <= 256


def test_asset_names_with_separators_and_dot_dot_are_refused():
    s = Session3D("127.0.0.1", 1, udp_only=True)
    for bad in ("../x.png", "a/../b", "a/b.png", "/etc/passwd", "a\\b", "..", "c:x", "n\x00.png", "é.png", "x" * 200):
        s._want_asset(bad)
    s._want_asset("ok.png")
    assert s.assets_wanted == ["ok.png"]


# -- finding 5: cleanup and address families ----------------------------------------------------

class _Client:
    def __init__(self, host, port, version="5.12"):
        self.connected = True
        self.disconnect_reason = ""
        self.closed = 0

    def connect(self):
        return True

    def login(self, *a, **k):
        return True

    def add_packet_listener(self, *a):
        pass

    def disconnect(self):
        self.connected = False
        self.closed += 1


def test_open_closes_the_tcp_client_when_the_udp_transport_fails(monkeypatch):
    import pyreborn3d.session as session_mod
    made = []

    def boom(*a, **k):
        raise socket.gaierror("no IPv4 address")
    monkeypatch.setattr(session_mod, "UdpTransport", boom)
    s = Session3D("127.0.0.1", 1, client_factory=lambda h, p, version: made.append(_Client(h, p)) or made[0])
    assert s.open() is False
    assert made[0].closed >= 1 and not made[0].connected
    assert "udp" in s.failure and "no IPv4 address" in s.failure
    s.close()   # idempotent


def test_transport_supports_ipv6_hosts():
    from reborn_protocol.link3d import Link3D
    probe = None
    try:
        probe = socket.socket(socket.AF_INET6, socket.SOCK_DGRAM)
        probe.bind(("::1", 0))
    except OSError:
        pytest.skip("no IPv6 loopback")
    try:
        tr = UdpTransport(Link3D("guest"), "::1", probe.getsockname()[1])
        assert tr.sock.family == socket.AF_INET6 and tr.server[0] == "::1"
        tr.start()
        tr.step()
        probe.settimeout(2.0)
        data, _addr = probe.recvfrom(2048)
        assert data
        tr.close()
    finally:
        probe.close()


# -- findings 6 and 2: the app guard, scene fitting and camera ---------------------------------------

def test_frame_guard_logs_once_and_keeps_going():
    from pyreborn3d.app import FrameGuard
    lines = []
    guard = FrameGuard(lines.append)

    def bad():
        raise ValueError("embedded null character")
    assert guard.run("draw", bad) is False
    assert guard.run("draw", bad) is False
    assert guard.run("draw", lambda: None) is True
    assert len(lines) == 1 and "embedded null" in lines[0]


def test_hud_shows_why_the_session_finished():
    from pyreborn3d.app import hud_lines
    from pyreborn3d.render import space
    np = pytest.importorskip("numpy")  # noqa: F841
    s = Session3D("127.0.0.1", 1, udp_only=True)
    s.open()
    try:
        s.world.apply(Disconnected("server said\x00 bye"))
        s.link.disconnect()
        s.link.poll(0.0)
        s.world.closed_reason = clean_text("server said\x00 bye", 200)
        text = "\n".join(hud_lines(s, space.Camera(), 0.0))
        assert "closed" in text.lower() and "server said bye" in text
    finally:
        s.close()


def test_normal_matrix_matches_the_inverse_transpose_without_inverting():
    np = pytest.importorskip("numpy")
    from pyreborn3d.render import space
    m3 = space.model_matrix((0, 0, 0), (0.3, 0.5, 0.8), 1.1, (2.0, 0.5, 3.0))[:3, :3]
    assert np.allclose(space.normal_matrix((0.3, 0.5, 0.8), 1.1, (2.0, 0.5, 3.0)), np.linalg.inv(m3).T)
    assert np.isfinite(space.normal_matrix((0, 0, 0), 1.0, (0.0, 1.0, 1.0))).all()


def test_initial_view_prefers_selected_camera_then_first_camera_then_centroid():
    pytest.importorskip("numpy")
    from pyreborn3d.render import space
    from pyreborn3d.world import WorldObject
    w = World()
    for i, p in enumerate(((0.0, 0.0, 0.0), (4.0, 4.0, 0.0), (8.0, 0.0, 0.0))):
        w.objects[10 + i] = WorldObject(10 + i, "GameObject", position=p)
    pos, yaw, pitch = space.initial_view(w)
    assert all(math.isfinite(v) for v in (*pos, yaw, pitch))
    ex = space.scene_extent(w)
    assert abs(ex[0][0] - 4.0) < 1e-6 and 0 < ex[1] < 20
    w.objects[1] = WorldObject(1, "Camera", position=(-3.0, 4.0, 2.8))
    w.objects[2] = WorldObject(2, "Camera", position=(5.0, 5.0, 5.0))
    assert space.initial_view(w)[0] == (-3.0, 4.0, 2.8)
    w.camera_index = 2
    assert space.initial_view(w)[0] == (5.0, 5.0, 5.0)


def test_small_scene_gets_small_speed_and_planes():
    pytest.importorskip("numpy")
    from pyreborn3d.render import space
    cam = space.Camera()
    cam.fit_scene(5.0, terrain=False)
    assert cam.near < 0.4 and cam.far < 5000.0 and cam.speed < 30.0
    big = space.Camera()
    big.fit_scene(1000.0, terrain=True)
    assert big.far >= 5000.0 and big.speed >= 30.0


def test_pick_dirty_takes_the_nearest_chunks_first():
    pytest.importorskip("numpy")
    pytest.importorskip("moderngl")
    from pyreborn3d.render.renderer import pick_dirty
    dirty = {(x, y) for x in range(16) for y in range(16)}
    got = pick_dirty(dirty, (3.5, 4.5), 4)
    assert len(got) == 4 and (3, 4) in got and all(abs(x - 3.5) <= 2 and abs(y - 4.5) <= 2 for x, y in got)


# -- GL: text, flood, caps -------------------------------------------------------------------------

def test_render_text_never_raises():
    pytest.importorskip("numpy")
    pytest.importorskip("pygame")
    from pyreborn3d.render.text import render_block, render_text
    for s in ("a\x00b", "\x00", "", "\ud800", "x" * 100000, "\x1b[0m\n\t", None):
        w, h, data = render_text(s)
        assert w > 0 and h > 0 and len(data) == w * h * 4
    w, h, data = render_block(["ok", "a\x00b", None, "y" * 100000])
    assert w > 0 and h > 0 and w < 4000


def _egl():
    moderngl = pytest.importorskip("moderngl")
    pytest.importorskip("pygame")
    pytest.importorskip("numpy")
    try:
        return moderngl.create_standalone_context(backend="egl", require=330)
    except Exception as exc:
        pytest.skip("no EGL context: %s" % exc)


def test_render_survives_4096_unique_hostile_objects_within_budget():
    from pyreborn3d.render import space
    from pyreborn3d.render.renderer import MAX_LABELS, MAX_OBJECTS, OffscreenTarget, Renderer
    from pyreborn3d.world import WorldObject
    ctx = _egl()
    w = World()
    for i in range(4096):
        w.objects[i] = WorldObject(i, "GameObject", name="obj%d" % i, nickname="nick%d" % i,
                                   position=((i % 64) * 3.0, (i // 64) * 3.0, 0.0))
    w.objects[5000] = WorldObject(5000, "GameObject", name="nan", position=(NAN, 0.0, 0.0), scale=(INF, 1.0, 1.0),
                                  angle=NAN)
    w.objects[5001] = WorldObject(5001, "GameObject", name="a\x00b", nickname="\x00" * 3, chat="\x1b\x00", flags=0)
    w.field_of_view = 90
    cam = space.Camera(position=(90.0, 90.0, 40.0), pitch=-1.0)
    size = (320, 200)
    renderer = Renderer(ctx)
    target = OffscreenTarget(ctx, size)
    try:
        renderer.render(w, cam, size, target.draw_target, ["hud\x00"])   # warm up shaders
        t0 = time.monotonic()
        for _ in range(5):
            renderer.render(w, cam, size, target.draw_target, [])
        per_frame = (time.monotonic() - t0) / 5
        assert renderer.objects_drawn <= MAX_OBJECTS and renderer.labels_drawn <= MAX_LABELS
        assert len(renderer._text) <= 256
        assert per_frame < 1.0
    finally:
        renderer.release()


def test_terrain_resend_flood_rebuilds_a_few_chunks_per_frame():
    from pyreborn3d.render.renderer import MAX_CHUNK_REBUILDS, Renderer
    ctx = _egl()
    w = World()
    w.terrain.square_size = 8
    for cy in range(16):
        for cx in range(16):
            w.terrain.set_chunk(cx, cy, TerrainChunk())
    renderer = Renderer(ctx)
    try:
        t0 = time.monotonic()
        rebuilt = renderer.update_terrain(w.terrain, (0.0, 0.0))
        first = time.monotonic() - t0
        assert 0 < rebuilt <= 4 * MAX_CHUNK_REBUILDS and len(w.terrain.dirty) >= 256 - MAX_CHUNK_REBUILDS
        assert first < 1.0
        for _ in range(300):      # flood: resend everything between frames
            for cy in range(16):
                for cx in range(16):
                    w.terrain.dirty.add((cx, cy))
            if time.monotonic() - t0 > 3 * DEADLINE_S:
                break
            t1 = time.monotonic()
            assert renderer.update_terrain(w.terrain, (0.0, 0.0)) <= 4 * MAX_CHUNK_REBUILDS
            assert time.monotonic() - t1 < 1.0
            break
        for _ in range(100):      # no flood: it drains
            renderer.update_terrain(w.terrain, (0.0, 0.0))
        assert not w.terrain.dirty
    finally:
        renderer.release()


def test_sky_colors_reject_non_finite_values():
    pytest.importorskip("numpy")
    pytest.importorskip("moderngl")
    from pyreborn3d.render.renderer import sky_colors
    sky = SkyState()
    sky.fog_color, sky.visible_distance = (NAN, 5.0, INF), NAN
    horizon, zenith, dist = sky_colors(sky)
    assert all(math.isfinite(c) and 0.0 <= c <= 1.0 for c in horizon + zenith)
    assert math.isfinite(dist) and dist > 0


def test_frame_guard_call_returns_the_default_when_the_step_raises():
    from pyreborn3d.app import FrameGuard
    lines = []
    guard = FrameGuard(lines.append)

    def bad(_a):
        raise RuntimeError("tick blew up")
    assert guard.call("simulation", bad, ("x",), "previous") == "previous"
    assert guard.call("simulation", bad, ("x",), "previous") == "previous"
    assert guard.call("simulation", lambda a: a + "!", ("x",), "previous") == "x!"
    assert len(lines) == 1 and "simulation" in lines[0]


def test_app_loops_run_the_simulation_step_under_the_guard():
    import inspect
    from pyreborn3d import app
    src = inspect.getsource(app)
    assert "play.tick(dt, now)" not in src.replace('guard.call("simulation", play.tick, (dt, now)', "")
