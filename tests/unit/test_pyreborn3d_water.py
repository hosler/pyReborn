"""Water blocks: validation, mesh, and an offscreen draw of a synthetic world."""
import math
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
np = pytest.importorskip("numpy")

from pyreborn3d import World  # noqa: E402
from pyreborn3d.controls import sample_terrain  # noqa: E402
from pyreborn3d.render import space, water  # noqa: E402
from reborn_protocol.link3d.objects import WaterBlockState  # noqa: E402


def _egl_context():
    from test_pyreborn3d_render import _egl_context as ctx
    return ctx()


def make_chunk(fn):
    from test_pyreborn3d_render import make_chunk as mk
    return mk(fn)


def block(**kw):
    st = WaterBlockState()
    st.position, st.scale = (10.0, 20.0, 5.0), (64.0, 32.0, 3.0)
    st.wave_magnitude, st.opacity = 0.5, 0.7
    st.textures = ("Water.PNG", "", "", "", "")
    for k, v in kw.items():
        setattr(st, k, v)
    return st


def test_surface_height_is_position_z_plus_scale_z_and_footprint_is_a_corner_box():
    s = water.sanitize_surface(3, block())
    assert s.height == 8.0 and s.origin == (10.0, 20.0) and s.extent == (64.0, 32.0)
    assert s.texture == "water" and s.alpha == 0.7
    verts, idx = water.surface_mesh(s)
    assert verts[:, 0].min() == 10.0 and verts[:, 0].max() == 74.0
    assert verts[:, 1].min() == 20.0 and verts[:, 1].max() == 52.0
    assert set(verts[:, 2]) == {8.0} and idx.max() < len(verts)


def test_a_block_turned_a_quarter_turn_about_its_position_covers_the_notes_footprint():
    # lab: a 512 x 256 block at the origin turned 90 degrees covers x 0..256, y -512..0
    h = math.sqrt(0.5)
    s = water.sanitize_surface(1, block(position=(0.0, 0.0, 0.0), scale=(512.0, 256.0, 1.0),
                                        rotation=(0.0, 0.0, h, h)))
    verts, _ = water.surface_mesh(s)
    assert verts[:, 0].min() == pytest.approx(0.0, abs=1e-3) and verts[:, 0].max() == pytest.approx(256.0, abs=1e-3)
    assert verts[:, 1].min() == pytest.approx(-512.0, abs=1e-3) and verts[:, 1].max() == pytest.approx(0.0, abs=1e-3)


def test_triangles_face_up():
    verts, idx = water.surface_mesh(water.sanitize_surface(1, block(rotation=(0.0, 0.0, 0.3, 0.9))))
    for a, b, c in idx.reshape(-1, 3)[:20]:
        n = np.cross(verts[b] - verts[a], verts[c] - verts[a])
        assert n[2] > 0


@pytest.mark.parametrize("bad", [
    dict(position=(float("nan"), 0.0, 0.0)), dict(position=(1e12, 0.0, 0.0)), dict(position=(0.0, 0.0)),
    dict(scale=(0.0, 10.0, 1.0)), dict(scale=(-5.0, 10.0, 1.0)), dict(scale=(1e9, 10.0, 1.0)),
    dict(scale=(float("inf"), 10.0, 1.0)), dict(rotation=(float("nan"), 0, 0, 1)), dict(rotation=None),
    dict(position=None)])
def test_unusable_blocks_are_dropped(bad):
    assert water.sanitize_surface(1, block(**bad)) is None


def test_odd_scalars_are_clamped_or_defaulted():
    s = water.sanitize_surface(1, block(wave_magnitude=1e30, opacity=float("nan"), textures=("../x/..", "", "", "", "")))
    assert s.wave == water.MAX_WAVE and s.alpha == water.DEFAULT_ALPHA and s.texture == ""
    assert water.sanitize_surface(1, block(wave_magnitude=-3.0, opacity=5.0)).alpha == 1.0
    assert water.sanitize_surface(1, block(wave_magnitude=-3.0)).wave == 0.0


def test_block_count_and_mesh_size_are_capped():
    many = {i: block() for i in range(1000)}
    assert len(water.surfaces(many)) == water.MAX_BLOCKS
    verts, idx = water.surface_mesh(water.sanitize_surface(1, block(scale=(16000.0, 16000.0, 1.0))))
    assert len(verts) == (water.MAX_CELLS + 1) ** 2 and len(idx) == water.MAX_CELLS ** 2 * 6


def test_wave_formula_matches_the_notes():
    s = water.sanitize_surface(1, block(wave_magnitude=1.0))
    assert water.wave_height(s, 0.0, 0.0, 0.0) == s.height
    t = (math.pi / 2) / water.WAVE_W
    assert water.wave_height(s, 0.0, 0.0, t) == pytest.approx(s.height + 0.5)


# -- offscreen ----------------------------------------------------------------------------------

def _scene(with_water, water_z=None):
    from pyreborn3d.world import WorldObject
    world = World()
    world.terrain.square_size = 8
    world.terrain.present = True
    for cy in range(2):
        for cx in range(2):
            world.terrain.set_chunk(cx, cy, make_chunk(lambda x, y: 160))
    ground = sample_terrain(world.terrain, -1000.0, -1000.0)
    top = ground.height if water_z is None else water_z
    world.field_of_view = 90
    if with_water:
        world.water[7] = block(position=(-1010.0, -1000.0, top - 1.0), scale=(20.0, 30.0, 1.0), wave_magnitude=0.0,
                               opacity=0.8, textures=("", "", "", "", ""))
    world.objects[1] = WorldObject(1, "GameObject", name="Box", position=(-1000.0, -1030.0, ground.height))
    world.control_index = 1
    return world, ground.height


def _shot(world, height, size=(320, 200)):
    from pyreborn3d.render.renderer import OffscreenTarget, Renderer
    ctx = _egl_context()
    cam = space.Camera(position=(-1000.0, -1040.0, height + 14.0), yaw=0.0, pitch=-0.5)
    renderer = Renderer(ctx)
    target = OffscreenTarget(ctx, size)
    renderer.update_terrain(world.terrain)
    renderer.render(world, cam, size, target.draw_target, [])
    px = np.frombuffer(target.read_rgb(), dtype=np.uint8).reshape(size[1], size[0], 3)[::-1].astype(int)
    drawn = renderer.water_drawn
    renderer.release()
    return px, drawn


def _save(name, px):
    out = os.environ.get("PYREBORN3D_TEST_SHOTS")
    if out:
        import pygame
        pygame.image.save(pygame.image.frombytes(np.ascontiguousarray(px[::-1].astype("uint8")).tobytes(),
                                                 (px.shape[1], px.shape[0]), "RGB"), os.path.join(out, name))


def test_water_is_drawn_translucent_over_terrain_and_only_where_the_block_is():
    base, none = _shot(*_scene(False))
    wet, drawn = _shot(*_scene(True))
    assert none == 0 and drawn == 1
    diff = np.abs(wet - base).sum(axis=2)
    assert (diff > 30).sum() > 200                       # a visible patch
    ys, xs = np.nonzero(diff > 30)
    assert xs.min() > 20 and xs.max() < 300              # and it is a patch, not the whole frame
    px = wet[ys, xs].mean(axis=0)
    assert px[2] > px[0]                                  # the tint is blue-ish over green-brown ground
    _save("m6a_test_water.png", wet)


def test_water_level_with_the_terrain_does_not_fight_it_at_the_shoreline():
    # 1 cm UNDER the terrain, 45 m from the camera: the clip-space bias must still let the surface win everywhere
    # in the patch (a surface exactly level or just under the ground would otherwise stipple or vanish)
    h0 = _scene(False)[1]
    world, h = _scene(True, water_z=h0 - 0.01)
    assert h == h0
    wet, _ = _shot(world, h)
    base, _ = _shot(*_scene(False))
    diff = np.abs(wet - base).sum(axis=2) > 30
    ys, xs = np.nonzero(diff)
    patch = wet[ys, xs]
    # coplanar with the terrain: every covered pixel carries the same blend, none shows bare ground
    assert patch.std(axis=0).max() < 12, patch.std(axis=0)
    ground = base[ys, xs]
    assert (np.abs(patch - ground).sum(axis=1) > 30).mean() > 0.97


# -- review fix: a water block that changes every frame must not rebuild every mesh every frame -------------------

def test_rebuilds_are_limited_per_frame_and_the_longest_waiting_go_first():
    from pyreborn3d.render import water
    stale = [(1, 10), (2, 3), (3, 7), (4, -1), (5, 0), (6, 9)]
    assert water.pick_rebuilds(stale, 4) == {4, 5, 2, 3}          # never built first, then oldest builds
    assert water.pick_rebuilds(stale, 0) == set() and water.pick_rebuilds([], 4) == set()
    assert len(water.pick_rebuilds([(i, -1) for i in range(100)], water.REBUILDS_PER_FRAME)) == water.REBUILDS_PER_FRAME


def test_a_changing_water_ghost_rebuilds_a_few_meshes_a_frame_and_keeps_drawing_the_old_ones():
    from pyreborn3d.render.renderer import OffscreenTarget, Renderer
    world, h = _scene(True)
    for i in range(20):
        world.water[100 + i] = block(position=(-1010.0 + i, -1000.0, h - 1.0), scale=(5.0, 5.0, 1.0),
                                     wave_magnitude=0.0, opacity=0.8, textures=("", "", "", "", ""))
    ctx = _egl_context()
    size = (160, 100)
    cam = space.Camera(position=(-1000.0, -1040.0, h + 14.0), yaw=0.0, pitch=-0.5)
    renderer = Renderer(ctx)
    target = OffscreenTarget(ctx, size)
    renderer.update_terrain(world.terrain)
    renderer.water_rebuilds_per_frame = 3
    built = []
    for frame in range(12):
        for i in range(20):                                       # every block changes every frame
            world.water[100 + i].position = (-1010.0 + i, -1000.0 + frame * 0.01, h - 1.0)
        renderer.render(world, cam, size, target.draw_target, [])
        built.append(renderer.water_rebuilt)
        if frame >= 7:
            assert renderer.water_drawn == 21                     # every block that has a mesh keeps drawing
    assert max(built) <= 3 and built[0] == 3
    assert renderer.water_drawn <= 21
    renderer.release()
