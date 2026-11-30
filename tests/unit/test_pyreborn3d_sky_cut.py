"""Sky bottom face (second flag) and the object draw-distance cut."""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
np = pytest.importorskip("numpy")


def test_object_cut_is_a_hard_centre_distance_cut_at_about_a_thousand_units():
    from pyreborn3d.render.renderer import OBJECT_CUT_DISTANCE, select_visible
    from pyreborn3d.world import WorldObject
    objs = [WorldObject(i, "GameObject", name="o%d" % i, position=(x, 0.0, 0.0))
            for i, x in enumerate((10.0, 999.0, 1001.0, -1500.0, 2400.0))]
    eye = np.array([0.0, 0.0, 0.0])
    out = select_visible(objs, {}, {}, -1, eye, 100)
    assert OBJECT_CUT_DISTANCE == 1000.0 and [o.index for o in out] == [0, 1]
    # the cut follows the camera: from x = 600 the objects at 999 and 1001 are both in, the one at -1500 is out
    out = select_visible(objs, {}, {}, -1, np.array([600.0, 0.0, 0.0]), 100)
    assert [o.index for o in out] == [1, 2, 0]
    assert [o.index for o in select_visible(objs, {}, {}, -1, eye, 100, max_distance=5000.0)] == [0, 1, 2, 3, 4]


def test_sky_bottom_face_draws_only_with_the_second_flag(tmp_path):
    import pygame
    from pyreborn3d import World
    from pyreborn3d.content.assets import AssetStore
    from pyreborn3d.render import space
    from reborn_protocol.link3d.objects import SkyState
    from test_pyreborn3d_content import _egl_context, _render
    ctx = _egl_context()
    surf = pygame.Surface((8, 8))
    surf.fill((250, 0, 250))
    pygame.image.save(surf, str(tmp_path / "floor.png"))
    cam = space.Camera(position=(0.0, 0.0, 5.0), yaw=0.0, pitch=-0.9)     # looking down, no terrain

    def shot(options):
        world = World()
        world.field_of_view = 70
        world.sky = SkyState(init=True, visible_distance=500.0, textures="-,-,-,-,-,floor.png", options=options)
        renderer, px = _render(ctx, world, cam, AssetStore(tmp_path), frames=8)
        renderer.release()
        return px.astype(int)

    on, off = shot((1, 1, 0)), shot((1, 0, 0))
    def magenta(px):
        return ((px[..., 0] > 200) & (px[..., 1] < 60) & (px[..., 2] > 200)).mean()

    assert magenta(on) > 0.3                                               # the floor fills the lower view
    assert magenta(off) == 0.0                                             # flag 2 off: the gradient only
    assert magenta(shot((0, 1, 0))) == 0.0                                 # flag 1 off: no sky textures at all
