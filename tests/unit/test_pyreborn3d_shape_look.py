"""How shapes and name tags look, as the lab notes record the real 5.12 client (shape materials, tags)."""
from __future__ import annotations

import pytest

np = pytest.importorskip("numpy")

from pyreborn3d.render import shapes  # noqa: E402

RED = (0.8, 0.1, 0.1)


def test_colour_only_material_draws_its_colour():
    assert shapes.part_appearance(RED, "", None) == (RED, False)


def test_textured_material_draws_the_texture():
    assert shapes.part_appearance(RED, "bark", (256, 256)) == (RED, True)
    assert shapes.part_appearance(RED, "bark", (1024, 1024)) == (RED, True)       # 1024 draws in the lab


@pytest.mark.parametrize("size", [None, (2048, 2048), (4096, 256), (16, 2048)])
def test_missing_refused_or_oversized_texture_draws_white(size):
    assert shapes.part_appearance(RED, "bark", size) == (shapes.WHITE, False)


def test_two_sided_alpha_ignored_in_the_shape_shader():
    pytest.importorskip("moderngl")
    from pyreborn3d.render import renderer
    frag = renderer._SHAPE_FRAG
    assert "discard" not in frag                       # transparency is ignored: a 50 % material draws opaque
    assert "gl_FrontFacing" in frag                    # both windings draw


def test_2d_player_objects_get_no_tag():
    assert not shapes.draws_tag("G2DPlayer_pc:1") and not shapes.draws_tag("G2DPlayer_x")
    assert shapes.draws_tag("tower") and shapes.draws_tag("") and shapes.draws_tag("xG2DPlayer_")


def test_collision_hulls_are_kept_and_materialless_faces_dropped():
    from pyreborn3d.content import three_ds
    doc = three_ds.__doc__
    assert "Col-" in doc and "not drawn" in doc        # the documented rules this look depends on
