"""Depth precision for a large scene: near plane from the camera's clearance, a water bias in metres."""
from __future__ import annotations

import math

import pytest

np = pytest.importorskip("numpy")

from pyreborn3d import World  # noqa: E402
from pyreborn3d.render import space, water  # noqa: E402

from .test_pyreborn3d_render import make_chunk  # noqa: E402
from .test_pyreborn3d_water import block  # noqa: E402


# -- the plane choice (pure) ------------------------------------------------------------------------------------

def test_near_plane_grows_with_clearance_and_stays_inside_its_bounds():
    base = space.NEAR_PLANE
    assert space.depth_near(base, clearance=2.0) == base           # low: the base plane
    assert space.depth_near(base, clearance=8.0) == base
    values = [space.depth_near(base, clearance=c) for c in (8, 50, 100, 300, 600, 5000)]
    assert values == sorted(values)
    assert values[2] > base and values[-1] == space.NEAR_MAX
    assert all(base <= v <= space.NEAR_MAX for v in values)


def test_near_plane_never_passes_a_close_object_or_a_non_finite_input():
    base = space.NEAR_PLANE
    assert space.depth_near(base, clearance=600.0, nearest=8.0) <= 2.0       # an object 8 m away stays in front
    assert space.depth_near(base, clearance=600.0, nearest=0.0) == base
    for bad in (math.nan, math.inf, -5.0):
        assert space.depth_near(base, clearance=bad) == base
    assert space.depth_near(0.02, clearance=600.0) >= 0.02                     # a small-scene base is never lowered
    assert space.depth_near(50.0, clearance=1.0) == 50.0                       # a larger base stands


def test_water_bias_is_in_metres_not_a_fixed_depth_fraction():
    # metres along the ray to the eye, whatever the clip planes: a vertex moved by m along its ray changes the
    # view depth by about m, so the 5 cm shows at every distance
    for near, far in ((0.4, 5000.0), (12.0, 5000.0), (16.0, 5000.0)):
        metres, step = water.bias_terms(near, far)
        assert 0.045 <= metres <= 0.1
        assert step == water.STEP_BIAS


def test_water_bias_is_applied_by_moving_the_vertex_not_by_a_per_vertex_clip_z_term():
    """A term added to clip z per vertex (k / w) explodes at a vertex a few metres from the eye and the triangle
    inherits it: the sea mesh (16 m cells) then showed through the ground around a walking player."""
    from pyreborn3d.render import renderer
    assert "u_bias_k" not in renderer._WATER_VERT
    assert "u_bias_m" in renderer._WATER_VERT and "u_cam" in renderer._WATER_VERT


# -- offscreen: a derived-like island at height ----------------------------------------------------------------------

def _island():
    """Land flat at 0.0, the sea floor at -1.0, the surface at -0.25 (the derived world's numbers)."""
    from pyreborn3d.world import WorldObject
    world = World()
    world.terrain.square_size = 1
    world.terrain.present = True
    half, radius = 128.0, 70.0
    for cy in range(16):
        for cx in range(16):
            def fn(i, j, cx=cx, cy=cy):
                x, y = (cx * 16 + i) + 0.5 - half, (cy * 16 + j) + 0.5 - half
                return 0 if math.hypot(x, y) < radius else -8          # wire units: 8 per metre
            world.terrain.set_chunk(cx, cy, make_chunk(fn))
    world.field_of_view = 90
    world.water[1] = block(position=(-half, -half, -0.25 - 1.0), scale=(2 * half, 2 * half, 1.0),
                           wave_magnitude=0.0, opacity=0.6, textures=("", "", "", "", ""))
    world.objects[1] = WorldObject(1, "GameObject", name="Near", position=(0.0, -radius - 20.0, 0.0),
                                   scale=(1.0, 1.0, 1.0))
    return world, radius


def _devices():
    moderngl = pytest.importorskip("moderngl")
    pytest.importorskip("pygame")
    out = []
    for index in range(4):
        try:
            out.append(moderngl.create_standalone_context(backend="egl", require=330, device_index=index))
        except Exception:
            continue
    if not out:
        pytest.skip("no EGL context")
    return out


def _render(ctx, world, cam, size, show_water=True):
    from pyreborn3d.render.renderer import OffscreenTarget, Renderer, SceneView
    saved = dict(world.water)
    if not show_water:
        world.water.clear()
    renderer, target = Renderer(ctx), OffscreenTarget(ctx, size)
    renderer.update_terrain(world.terrain, budget=1000)
    renderer.render(world, cam, size, target.draw_target, [], SceneView(box_unit=1.8))
    px = np.frombuffer(target.read_rgb(), dtype=np.uint8).reshape(size[1], size[0], 3)[::-1].astype(int)
    world.water.update(saved)
    renderer.release()
    return px


@pytest.mark.parametrize("height", [10, 100, 300, 600])
def test_water_edge_is_stable_and_never_swallows_the_land_at_any_height(height):
    world, radius = _island()
    size = (320, 200)
    pitch = -math.radians(40 if height < 50 else 60)
    for ctx in _devices():
        cam = space.Camera(position=(0.0, -radius * 1.1, float(height)), yaw=0.0, pitch=pitch)
        a = _render(ctx, world, cam, size)
        dry = _render(ctx, world, cam, size, show_water=False)
        cam.position = (0.004, -radius * 1.1 + 0.004, float(height))          # well under a pixel
        b = _render(ctx, world, cam, size)
        wet_a, wet_b = np.abs(a - dry).sum(axis=2) > 12, np.abs(b - dry).sum(axis=2) > 12
        assert wet_a.sum() > 500                                               # there is water to compare
        assert (wet_a ^ wet_b).sum() <= 0.002 * wet_a.sum(), (height, (wet_a ^ wet_b).sum(), wet_a.sum())
        # the island's middle is 0.25 m above the surface: the water must not be drawn over it
        clip = cam.view_projection(size[0] / size[1]) @ np.array([0.0, 0.0, 0.0, 1.0])
        px, py = int((clip[0] / clip[3] * 0.5 + 0.5) * size[0]), int((0.5 - clip[1] / clip[3] * 0.5) * size[1])
        patch = (slice(max(py - 3, 0), py + 4), slice(max(px - 3, 0), px + 4))
        assert np.abs(a[patch] - dry[patch]).sum(axis=2).max() <= 12, (height, "water over dry land")


def test_a_box_at_ground_level_still_draws_near_the_camera():
    world, radius = _island()
    size = (320, 200)
    for ctx in _devices():
        cam = space.Camera(position=(0.0, -radius - 26.0, 2.0), yaw=0.0, pitch=-0.05)
        with_box = _render(ctx, world, cam, size)
        world.objects.pop(1)
        without = _render(ctx, world, cam, size)
        _restore(world)
        assert (np.abs(with_box - without).sum(axis=2) > 40).sum() > 150


def _restore(world):
    from pyreborn3d.world import WorldObject
    world.objects[1] = WorldObject(1, "GameObject", name="Near", position=(0.0, -90.0, 0.0), scale=(1.0, 1.0, 1.0))


#: (x, y, height, yaw, pitch in degrees): poses where the per-vertex clip-z bias showed the sea over the ground
_WALKING_POSES = [(-14.0, -2.0, 3.0, 3.5, -20), (-14.0, 13.0, 3.0, 3.5, -35), (2.5, -2.0, 3.0, 3.5, -20),
                  (14.5, 5.0, 6.0, 0.3, -35), (-6.0, -2.0, 6.0, 3.5, -35), (14.5, -2.0, 3.0, 5.0, -20),
                  (-6.0, -2.0, 3.0, 0.3, -20), (2.5, 13.0, 3.0, 3.5, -35), (-14.0, 13.0, 6.0, 3.5, -20),
                  (8.0, 5.0, 10.0, 0.3, -35)]


@pytest.mark.parametrize("pose", _WALKING_POSES)
def test_follow_height_camera_on_land_never_shows_the_sea_through_the_ground(pose):
    """The player walking on the island with the follow camera (a few metres up, pitched down): grid vertices of
    the sea mesh (16 m cells) are within a few metres of the eye and the ground is 0.25 m above the surface. The
    lower half of the view looks at ground only (the sea is far past it): no water pixel there."""
    world, _radius = _island()
    size = (320, 200)
    x, y, height, yaw, pitch = pose
    for ctx in _devices():
        cam = space.Camera(position=(x, y, height), yaw=yaw, pitch=math.radians(pitch))
        wet = _render(ctx, world, cam, size)
        dry = _render(ctx, world, cam, size, show_water=False)
        lower = (np.abs(wet - dry).sum(axis=2) > 12)[size[1] // 2:]
        assert lower.sum() == 0, int(lower.sum())
