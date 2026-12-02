"""Tests for the 3D client's drawing side: conventions, camera maths, terrain meshes, a GL smoke.

Mesh and camera tests need numpy; the GL smoke needs moderngl, pygame and an EGL context. Each
skips when its piece is absent, so CI without those wheels stays green.
"""
import math

import pytest

np = pytest.importorskip("numpy")

from pyreborn3d import World  # noqa: E402
from pyreborn3d.render import space  # noqa: E402
from pyreborn3d.render.shapes import box_mesh, shape_color  # noqa: E402
from pyreborn3d.render.terrain_mesh import (CHUNK, VERTS, build_chunk_mesh, height_window,  # noqa: E402
                                            with_neighbours)
from reborn_protocol.link3d.terrain import TerrainChunk  # noqa: E402


# -- conventions and camera maths ---------------------------------------------------------------

def test_yaw_zero_looks_north_and_positive_yaw_turns_east():
    assert np.allclose(space.forward_vector(0.0, 0.0), (0, 1, 0))
    assert np.allclose(space.forward_vector(math.pi / 2, 0.0), (1, 0, 0), atol=1e-12)
    assert np.allclose(space.forward_vector(0.0, math.pi / 2), (0, 0, 1), atol=1e-12)
    assert np.allclose(space.right_vector(0.0), (1, 0, 0))


def test_look_at_puts_the_target_ahead_and_east_to_the_right():
    view = space.look_at((0, 0, 0), (0, 10, 0))
    ahead = view @ np.array([0, 10, 0, 1.0])
    assert np.allclose(ahead[:3], (0, 0, -10))          # GL looks down -z
    east = view @ np.array([5, 10, 0, 1.0])
    assert east[0] > 0                                  # east is screen-right when facing north
    up = view @ np.array([0, 10, 5, 1.0])
    assert up[1] > 0                                    # world up is screen-up


def test_perspective_centre_and_edges():
    cam = space.Camera(position=(0, 0, 0), yaw=0.0, pitch=0.0, fov_degrees=90.0)
    vp = cam.view_projection(16 / 9)
    centre = vp @ np.array([0, 10, 0, 1.0])
    assert abs(centre[0] / centre[3]) < 1e-9 and abs(centre[1] / centre[3]) < 1e-9
    edge = vp @ np.array([10, 10, 0, 1.0])              # 45 degrees right: the horizontal FOV edge
    assert edge[0] / edge[3] == pytest.approx(1.0)


def test_vertical_fov_follows_aspect_and_defaults():
    assert space.vertical_fov(90.0, 1.0) == pytest.approx(math.pi / 2)
    assert space.vertical_fov(90.0, 2.0) < space.vertical_fov(90.0, 1.0)
    assert space.Camera().horizontal_fov == space.DEFAULT_FOV_DEGREES
    assert space.Camera(fov_degrees=60.0).horizontal_fov == 60.0


def test_positive_angle_about_z_turns_clockwise_seen_from_above():
    rot = space.axis_angle_matrix((0, 0, 1), math.pi / 2)
    assert np.allclose(rot @ np.array([1.0, 0, 0]), (0, -1, 0), atol=1e-12)
    assert np.allclose(space.axis_angle_matrix((0, 0, 0), 1.0), np.identity(3))


# -- rotation sense: the wire's axis+angle turns clockwise, an object's eulerrotation counter-clockwise --

#: (degrees, +y after a wire (0, 0, 1) turn, +y after an object eulerrotation "0 0 <angle>"), by hand
SENSE_CASES = [
    (0.0, (0.0, 1.0), (0.0, 1.0)),
    (90.0, (1.0, 0.0), (-1.0, 0.0)),
    (180.0, (0.0, -1.0), (0.0, -1.0)),
    (270.0, (-1.0, 0.0), (1.0, 0.0)),
    (37.0, (0.6018150232, 0.7986355100), (-0.6018150232, 0.7986355100)),
]


@pytest.mark.parametrize("degrees,wire_fwd,euler_fwd", SENSE_CASES)
def test_wire_axis_angle_turns_clockwise_seen_from_above(degrees, wire_fwd, euler_fwd):
    a = math.radians(degrees)
    m = space.axis_angle_matrix((0, 0, 1), a)
    assert np.allclose(m @ np.array([0.0, 1, 0]), (*wire_fwd, 0.0), atol=1e-9)
    # the same turn about -z is the opposite sense
    back = space.axis_angle_matrix((0, 0, -1), a)
    assert np.allclose(back @ np.array([0.0, 1, 0]), (*euler_fwd, 0.0), atol=1e-9)
    mm = space.model_matrix((5, 6, 7), (0, 0, 1), a, (2, 2, 2))
    assert np.allclose(mm @ np.array([0.0, 1, 0, 1]), (5 + 2 * wire_fwd[0], 6 + 2 * wire_fwd[1], 7, 1), atol=1e-9)


@pytest.mark.parametrize("degrees,wire_fwd,euler_fwd", SENSE_CASES)
def test_object_eulerrotation_turns_counter_clockwise_seen_from_above(degrees, wire_fwd, euler_fwd):
    from pyreborn3d.scripts import scene_overrides as so
    a = math.radians(degrees)
    axis, angle = so.object_euler_to_axis_angle(0.0, 0.0, a)
    m = space.axis_angle_matrix(axis, angle)
    assert np.allclose(m @ np.array([0.0, 1, 0]), (*euler_fwd, 0.0), atol=1e-9)
    assert np.allclose(np.asarray(so.object_euler_matrix(0.0, 0.0, a)), m, atol=1e-9)
    # a model whose face looks along -y at rest, written "0 0 <pi - heading>", faces the heading
    heading = a
    axis, angle = so.object_euler_to_axis_angle(0.0, 0.0, math.pi - heading)
    face = space.axis_angle_matrix(axis, angle) @ np.array([0.0, -1, 0])
    assert np.allclose(face, (*wire_fwd, 0.0), atol=1e-9)
    # reading the rotation back gives the same rotation
    back = so.axis_angle_to_object_euler(axis, angle)
    assert np.allclose(np.asarray(so.object_euler_matrix(*back)),
                       np.asarray(so.object_euler_matrix(0.0, 0.0, math.pi - heading)), atol=1e-9)


def _rx(a):
    c, s = math.cos(a), math.sin(a)
    return np.array([[1, 0, 0], [0, c, -s], [0, s, c]])


def _ry(a):
    c, s = math.cos(a), math.sin(a)
    return np.array([[c, 0, s], [0, 1, 0], [-s, 0, c]])


def _rz(a):
    c, s = math.cos(a), math.sin(a)
    return np.array([[c, -s, 0], [s, c, 0], [0, 0, 1]])


def test_object_eulerrotation_matches_the_real_clients_read_backs():
    """The real 5.12's own answers (third-party/Graal_analysis/torque/conformance/results.tsv:6 and :92): "0 0 90"
    (radians) reads forward (-0.893996596, -0.448073625, 0) and transform axis (0, 0, -1) at 116.62015253
    degrees; a forward of +x reads "0 0 -1.570796251"; "1 2 3" is the right-handed Rz(3) Rx(1) Ry(2), which
    the client reads back as the same matrix in Rx Ry Rz form (2.370846271, -1.252003312, 0.245741143)."""
    from pyreborn3d.scripts import scene_overrides as so
    m = space.axis_angle_matrix(*so.object_euler_to_axis_angle(0.0, 0.0, 90.0))
    assert np.allclose(m @ np.array([0.0, 1, 0]), (-0.893996596, -0.448073625, 0.0), atol=1e-6)
    assert np.allclose(m, space.axis_angle_matrix((0, 0, -1), math.radians(116.62015253)), atol=1e-6)
    to_east = space.axis_angle_matrix((0, 0, 1), math.pi / 2)            # +y -> +x on the wire
    assert np.allclose(to_east @ np.array([0.0, 1, 0]), (1, 0, 0), atol=1e-12)
    assert so.axis_angle_to_object_euler((0, 0, 1), math.pi / 2) == pytest.approx((0.0, 0.0, -1.570796251),
                                                                                  abs=1e-6)
    e = np.asarray(so.object_euler_matrix(1.0, 2.0, 3.0))
    assert np.allclose(e, _rz(3.0) @ _rx(1.0) @ _ry(2.0), atol=1e-12)
    assert np.allclose(e, _rx(2.370846271) @ _ry(-1.252003312) @ _rz(0.245741143), atol=1e-6)
    # the Camera keeps its own sense: positive yaw turns toward +x (the chase camera scripts rely on it)
    cam = np.asarray(so.euler_matrix(0.0, 0.0, math.pi / 2))
    assert np.allclose(cam[:, 1], (1, 0, 0), atol=1e-12)


def test_both_draw_paths_get_the_same_model_rotation(monkeypatch):
    """A scripted object with a vertex shader goes through the server program or, without one, the native
    shape path; both are handed the same rotation (the server path keeps the pose index in scale.x)."""
    from types import SimpleNamespace
    from pyreborn3d.render import renderer as R
    from pyreborn3d.scripts.scene_overrides import SceneOverrides
    from pyreborn3d.world import WorldObject
    store = SceneOverrides()
    store.write_object(5, "eulerrotation", "0 0 %f" % (math.pi - math.radians(37.0)))
    store.write_object(5, "scale", "%f 1 1" % (1 + 3 / 128))
    store.write_object(5, "vertexshader", "void main() { gl_Position = ftransform(); }")
    store.write_object(5, "shape", "a.3ds")
    obj = WorldObject(5, "GameObject", name="ChildLink", position=(1.0, 2.0, 3.0), shape="a.3ds")
    world = SimpleNamespace(control_index=-1, sun=None, overrides=store)
    got = {}
    for server in (True, False):
        r = R.Renderer.__new__(R.Renderer)
        r._view, r.environment, r._effs, r._overrides = R.SceneView(), None, {}, store
        r.overrides_applied = r.pose_scales_ignored = r.server_draws = 0
        r._programs, r._matrix_cache = {}, {}
        r.gpu = SimpleNamespace(shape=lambda name: SimpleNamespace(parts=[object()]))
        monkeypatch.setattr(r, "_server_program", lambda index, ov, s=server: object() if s else None,
                            raising=False)
        r._draw_shape_server = lambda shape, program, model, normal, lit, s=server: got.__setitem__(s, model)
        r._draw_shape = lambda shape, model, normal, lit, *cached, s=server: got.__setitem__(s, model)
        r._draw_objects(world, [obj])
    rot = {k: m[:3, :3] / np.linalg.norm(m[:3, :3], axis=0) for k, m in got.items()}
    assert np.allclose(rot[True], rot[False], atol=1e-12)
    assert np.allclose(got[True][:3, 0], rot[True][:, 0] * (1 + 3 / 128))         # the pose index rides scale.x
    face = rot[True] @ np.array([0.0, -1, 0])
    assert np.allclose(face, (0.6018150232, 0.7986355100, 0.0), atol=1e-9)        # heading 37 degrees
    assert np.allclose(got[True][:3, 3], (1, 2, 3)) and np.allclose(got[False][:3, 3], (1, 2, 3))


def test_model_matrix_treats_zero_scale_as_unit():
    m = space.model_matrix((1, 2, 3), (0, 0, 1), 0.0, (0, 0, 0))
    assert np.allclose(m @ np.array([1.0, 1, 1, 1]), (2, 3, 4, 1))
    m2 = space.model_matrix((0, 0, 0), (0, 0, 1), 0.0, (2, 3, 4))
    assert np.allclose(m2 @ np.array([1.0, 1, 1, 1]), (2, 3, 4, 1))


def test_follow_camera_orbits_behind_the_target_and_free_camera_moves():
    cam = space.Camera(mode=space.MODE_FOLLOW, target=(0, 0, 10), yaw=0.0, pitch=0.0, distance=12.0)
    assert np.allclose(cam.eye, (0, -12, 10))
    free = space.Camera(position=(0, 0, 0), yaw=math.pi / 2)
    free.move_free(5.0, 2.0, 1.0)
    assert np.allclose(free.position, (5, -2, 1), atol=1e-9)
    free.look(0.0, 10.0)
    assert free.pitch == pytest.approx(space.PITCH_LIMIT)


def test_camera_spec_parses_degrees_and_rejects_short_input():
    pos, yaw, pitch = space.parse_camera_spec("1,2,3,90,-30")
    assert pos == (1, 2, 3) and yaw == pytest.approx(math.pi / 2) and pitch == pytest.approx(-math.pi / 6)
    with pytest.raises(ValueError):
        space.parse_camera_spec("1,2,3")


def test_project_point_rejects_points_behind_the_camera():
    vp = space.Camera(position=(0, 0, 0)).view_projection(1.0)
    assert space.project_point(vp, (0, 10, 0)) is not None
    assert space.project_point(vp, (0, -10, 0)) is None


# -- shapes -------------------------------------------------------------------------------------

def test_box_faces_wind_counter_clockwise_seen_from_outside():
    verts, idx = box_mesh()
    for tri in idx.reshape(-1, 3):
        p = verts[tri, :3].astype(float)
        n = verts[tri[0], 3:6].astype(float)
        assert np.dot(np.cross(p[1] - p[0], p[2] - p[0]), n) > 0
    assert verts[:, :3].max() == 1.0 and verts[:, :3].min() == -1.0


def test_shape_color_is_stable_and_differs_by_name():
    assert shape_color("tree.3ds") == shape_color("tree.3ds")
    assert shape_color("tree.3ds") != shape_color("house.3ds")
    assert all(0.0 <= c <= 1.0 for c in shape_color("x"))


# -- terrain meshes -----------------------------------------------------------------------------

def make_chunk(fn=lambda x, y: 0, holes=()):
    c = TerrainChunk()
    c.heights = [int(fn(i % 16, i // 16)) for i in range(256)]
    for x, y in holes:
        c.holes[y * 16 + x] = 1
    return c


def terrain_with(chunks, square_size=8):
    t = World().terrain
    t.square_size = square_size
    for key, chunk in chunks.items():
        t.set_chunk(key[0], key[1], chunk)
    return t


def test_flat_chunk_has_up_normals_and_two_triangles_per_square():
    t = terrain_with({(0, 0): make_chunk(lambda x, y: 80)})        # 80 wire units = 10 world units
    mesh = build_chunk_mesh(t, 0, 0)
    assert mesh.vertices.shape == (VERTS * VERTS, 9) and mesh.triangle_count == CHUNK * CHUNK * 2
    assert np.allclose(mesh.vertices[:, 2], 10.0)
    assert np.allclose(mesh.vertices[:, 3:6], (0, 0, 1))


def test_positions_start_at_the_centred_origin_and_step_by_square_size():
    t = terrain_with({(0, 0): make_chunk(), (1, 0): make_chunk()}, square_size=8)
    v0 = build_chunk_mesh(t, 0, 0).vertices
    v1 = build_chunk_mesh(t, 1, 0).vertices
    assert (v0[0, 0], v0[0, 1]) == (-1024.0, -1024.0)
    assert v0[1, 0] - v0[0, 0] == 8.0 and v0[VERTS, 1] - v0[0, 1] == 8.0
    assert v1[0, 0] == -1024.0 + 16 * 8


def test_every_triangle_faces_up():
    t = terrain_with({(0, 0): make_chunk(lambda x, y: x * 3 + y * 2)})
    mesh = build_chunk_mesh(t, 0, 0)
    pos = mesh.vertices[:, :3].astype(float)
    for tri in mesh.indices.reshape(-1, 3):
        a, b, c = pos[tri]
        assert np.cross(b - a, c - a)[2] > 0


def test_slope_tilts_the_normal_away_from_the_rise():
    t = terrain_with({(0, 0): make_chunk(lambda x, y: x * 16)})    # rises 2 units per square toward +x
    n = build_chunk_mesh(t, 0, 0).vertices[8 * VERTS + 8, 3:6]
    assert n[0] < -0.1 and abs(n[1]) < 1e-6 and n[2] > 0


def test_hole_squares_get_no_triangles():
    t = terrain_with({(0, 0): make_chunk(holes=[(3, 4), (5, 5)])})
    mesh = build_chunk_mesh(t, 0, 0)
    assert mesh.triangle_count == (CHUNK * CHUNK - 2) * 2
    first_hole = (4 * VERTS + 3)
    assert first_hole not in set(mesh.indices.reshape(-1, 6)[:, 0].tolist())


def test_chunk_edge_reads_the_neighbour_and_replicates_when_it_is_missing():
    t = terrain_with({(0, 0): make_chunk(lambda x, y: 8), (1, 0): make_chunk(lambda x, y: 160)})
    right_col = build_chunk_mesh(t, 0, 0).vertices.reshape(VERTS, VERTS, 9)[:CHUNK, 16, 2]
    assert np.allclose(right_col, 20.0)                # the neighbour's first column
    alone = terrain_with({(0, 0): make_chunk(lambda x, y: 8)})
    assert np.allclose(build_chunk_mesh(alone, 0, 0).vertices.reshape(VERTS, VERTS, 9)[:, 16, 2], 1.0)
    assert height_window(alone.chunks, 0, 0).shape == (VERTS + 2, VERTS + 2)


def test_neighbour_rebuild_set_includes_existing_low_side_chunks_only():
    existing = {(0, 0), (1, 0), (0, 1), (1, 1)}
    assert with_neighbours([(1, 1)], existing) == [(0, 0), (0, 1), (1, 0), (1, 1)]
    assert with_neighbours([(0, 0)], existing) == [(0, 0)]


def test_unknown_square_size_and_missing_chunk_are_refused():
    t = terrain_with({(0, 0): make_chunk()}, square_size=0)
    with pytest.raises(ValueError):
        build_chunk_mesh(t, 0, 0)
    t.square_size = 8
    with pytest.raises(KeyError):
        build_chunk_mesh(t, 3, 3)


# -- GL smoke -----------------------------------------------------------------------------------

def _egl_context():
    moderngl = pytest.importorskip("moderngl")
    pytest.importorskip("pygame")
    try:
        return moderngl.create_standalone_context(backend="egl", require=330)
    except Exception as exc:  # no EGL device in this environment
        pytest.skip("no EGL context: %s" % exc)


def test_offscreen_render_draws_terrain_object_and_label():
    from reborn_protocol.link3d.objects import SkyState
    from pyreborn3d.render.renderer import OffscreenTarget, Renderer, sky_colors
    from pyreborn3d.world import WorldObject

    ctx = _egl_context()
    world = World()
    world.terrain.square_size = 8
    for cy in range(2):
        for cx in range(2):
            world.terrain.set_chunk(cx, cy, make_chunk(lambda x, y: 224))
    sky = SkyState()
    sky.fog_color, sky.visible_distance = (0.9, 0.2, 0.2), 1000.0
    world.sky = sky
    obj = WorldObject(1, "GameObject", name="Box", nickname="Boxy", position=(-1000.0, -1000.0, 32.0))
    world.objects[1] = obj
    world.control_index = 1
    world.field_of_view = 90
    cam = space.Camera(position=(-1000.0, -1030.0, 36.0), yaw=0.0, pitch=-0.2)
    size = (320, 200)
    renderer = Renderer(ctx)
    target = OffscreenTarget(ctx, size)
    assert renderer.update_terrain(world.terrain) == 4
    assert renderer.update_terrain(world.terrain) == 0      # nothing dirty any more
    renderer.render(world, cam, size, target.draw_target, ["hud line"])
    px = np.frombuffer(target.read_rgb(), dtype=np.uint8).reshape(size[1], size[0], 3)[::-1]
    horizon, zenith, _ = sky_colors(sky)
    assert renderer.triangles == 4 * 16 * 16 * 2 and renderer.objects_drawn == 1 and renderer.labels_drawn == 1
    top = px[2, 310].astype(int)                                    # sky: a blend of horizon and zenith
    for c in range(3):
        lo, hi = sorted((horizon[c], zenith[c]))
        assert lo * 255 - 3 <= top[c] <= hi * 255 + 3
    ground = px[190, 160].astype(int)                               # near the bottom: lit terrain, not fog
    assert ground[1] > ground[0] and ground[1] > ground[2]          # green ground
    box = px[80:130, 130:190].astype(int)                           # the own object's orange box
    assert ((box[..., 0] > 150) & (box[..., 2] < 80)).any()
    renderer.release()


# -- review batch: figure instancing, budgets, shadows over no ground -------------------------------------------

def _crowd_world(n, scale=(0.0, 0.0, 0.0), nickname=True, terrain=True):
    from pyreborn3d.world import WorldObject
    world = World()
    if terrain:
        world.terrain.square_size = 8
        for cy in range(2):
            for cx in range(2):
                world.terrain.set_chunk(cx, cy, make_chunk(lambda x, y: 224))
    side = int(math.ceil(math.sqrt(n)))
    for i in range(n):
        x, y = -1020.0 + (i % side) * 2.0, -1020.0 + (i // side) * 2.0
        world.objects[i + 1] = WorldObject(i + 1, "GameObject", name="P%d" % i, nickname=("P%d" % i) if nickname else "",
                                           position=(x, y, 32.0), scale=scale)
    world.control_index = 1
    world.field_of_view = 90
    return world


def test_1024_players_render_fast_within_the_draw_call_budget():
    import time
    from pyreborn3d.render.renderer import MAX_DRAW_CALLS, OffscreenTarget, Renderer, SceneView
    ctx = _egl_context()
    world = _crowd_world(1024)
    cam = space.Camera(position=(-1010.0, -1060.0, 40.0), yaw=0.0, pitch=-0.4)
    size = (320, 200)
    renderer, target = Renderer(ctx), OffscreenTarget(ctx, size)
    renderer.update_terrain(world.terrain)
    view = SceneView(box_unit=1.8)
    for _ in range(3):
        renderer.render(world, cam, size, target.draw_target, [], view)
    ctx.finish()
    t0 = time.perf_counter()
    for _ in range(5):
        renderer.render(world, cam, size, target.draw_target, [], view)
        ctx.finish()
    per_frame = (time.perf_counter() - t0) / 5
    assert renderer.draw_calls <= MAX_DRAW_CALLS and renderer.objects_drawn >= 1000
    assert per_frame < 0.050, per_frame     # GPU-bound; measured 8 ms here, 50 ms still catches a draw-call blowup
    renderer.release()


def test_box_fallback_respects_the_draw_call_budget(monkeypatch):
    from pyreborn3d.render import renderer as rmod
    ctx = _egl_context()
    world = _crowd_world(200, scale=(1.0, 1.0, 1.0), nickname=False)
    monkeypatch.setattr(rmod, "MAX_DRAW_CALLS", 10)
    cam = space.Camera(position=(-1010.0, -1060.0, 40.0), yaw=0.0, pitch=-0.4)
    size = (160, 100)
    renderer, target = rmod.Renderer(ctx), rmod.OffscreenTarget(ctx, size)
    renderer.update_terrain(world.terrain)
    renderer.render(world, cam, size, target.draw_target, [], rmod.SceneView(box_unit=1.8))
    assert 0 < renderer.draw_calls <= 10
    renderer.release()


def _count_shadow_discs(ctx, world):
    from pyreborn3d.render.renderer import OffscreenTarget, Renderer, SceneView
    cam = space.Camera(position=(-1000.0, -1030.0, 40.0), yaw=0.0, pitch=-0.2)
    size = (160, 100)
    renderer, target = Renderer(ctx), OffscreenTarget(ctx, size)
    renderer.update_terrain(world.terrain)
    count = [0]
    real = renderer.disc.vao

    class Spy:
        def render(self, *a, **k):
            count[0] += 1
            return real.render(*a, **k)
    renderer.disc.vao = Spy()
    renderer.render(world, cam, size, target.draw_target, [], SceneView(box_unit=1.8))
    renderer.disc.vao = real
    renderer.release()
    return count[0]


def test_no_shadow_over_a_hole_outside_the_grid_or_a_missing_chunk():
    ctx = _egl_context()
    world = _crowd_world(1)
    assert _count_shadow_discs(ctx, world) == 1                       # on ground: one disc
    world.objects[1].position = (1.0e6, 1.0e6, 32.0)                   # beyond the 256 x 256 grid
    assert _count_shadow_discs(ctx, world) == 0
    holes = _crowd_world(1, terrain=False)
    holes.terrain.square_size = 8
    every = [(x, y) for x in range(16) for y in range(16)]
    for cy in range(2):
        for cx in range(2):
            holes.terrain.set_chunk(cx, cy, make_chunk(lambda x, y: 224, holes=every))
    assert _count_shadow_discs(ctx, holes) == 0
    missing = _crowd_world(1, terrain=False)
    missing.terrain.square_size = 8
    missing.terrain.set_chunk(1, 1, make_chunk(lambda x, y: 224))      # the player stands in chunk (0, 0)
    assert _count_shadow_discs(ctx, missing) == 0
