"""Which objects get a name label: players and explicit text, not plain object names; F3 shows them all."""
from __future__ import annotations

import pytest

pytest.importorskip("numpy")

from pyreborn3d.controls import InputState  # noqa: E402
from pyreborn3d.render.shapes import label_lines  # noqa: E402


def test_plain_object_names_are_not_labelled_by_default():
    assert label_lines("house3.3ds", "", "", False) == ("", "")
    assert label_lines("Door: chicken2.nw", "", "", False) == ("", "")
    assert label_lines("Sign 12,40", "", "", False) == ("", "")     # a sign with no text carries no label


def test_players_nicknames_and_chat_are_labelled():
    assert label_lines("G3DPlayer", "bob", "", False) == ("bob", "")
    assert label_lines("x", "", "hello", False) == ("", "hello")
    assert label_lines("x", "bob", "hello", False) == ("bob", "hello")


def test_sign_text_in_the_name_is_labelled():
    assert label_lines("Sign: Want a drink for 5 rupees?", "", "", False) == ("Sign: Want a drink for 5 rupees?", "")
    assert label_lines("sign: lower", "", "", False)[0] == "sign: lower"
    assert label_lines("Signpost", "", "", False) == ("", "")      # the prefix includes its colon


def test_show_all_draws_every_name_but_never_for_a_2d_player_object():
    assert label_lines("house3.3ds", "", "", True) == ("house3.3ds", "")
    assert label_lines("G2DPlayer_pc:1", "nick", "hi", True) == ("", "")
    assert label_lines("G2DPlayer_pc:1", "", "", False) == ("", "")


def test_name_is_capped():
    assert len(label_lines("n" * 300, "", "", True)[0]) == 64
    assert label_lines("x", "", "c" * 500, False)[1] == "c" * 89 + "..."


def test_names_toggle_is_off_by_default_and_flips():
    inp = InputState()
    assert inp.names_visible is False
    inp.toggle_names()
    assert inp.names_visible is True
    inp.toggle_names()
    assert inp.names_visible is False


def test_hint_lines_name_the_key():
    from pyreborn3d.app import KEY_HINTS
    assert all("F3" in text for text in KEY_HINTS.values())


def _egl():
    moderngl = pytest.importorskip("moderngl")
    pytest.importorskip("pygame")
    try:
        return moderngl.create_standalone_context(backend="egl", require=330)
    except Exception as exc:
        pytest.skip("no EGL context: %s" % exc)


def _village():
    from pyreborn3d import World
    from pyreborn3d.world import WorldObject
    from .test_pyreborn3d_render import make_chunk
    world = World()
    world.terrain.square_size = 8
    for cy in range(2):
        for cx in range(2):
            world.terrain.set_chunk(cx, cy, make_chunk(lambda x, y: 224))
    objs = [WorldObject(1, "GameObject", name="Tree", position=(-1000.0, -1000.0, 32.0)),
            WorldObject(2, "GameObject", name="Sign: hello", position=(-1002.0, -1000.0, 32.0)),
            WorldObject(3, "GameObject", name="Chest", chat="open me", position=(-998.0, -1000.0, 32.0)),
            WorldObject(4, "GameObject", name="Rock", nickname="Rocky", position=(-996.0, -1000.0, 32.0))]
    for o in objs:
        world.objects[o.index] = o
    world.field_of_view = 90
    return world


def _frame(show_all=False, labels=True):
    from pyreborn3d.render import space
    from pyreborn3d.render.renderer import OffscreenTarget, Renderer, SceneView
    ctx = _egl()
    world = _village()
    renderer = Renderer(ctx)
    size = (320, 200)
    target = OffscreenTarget(ctx, size)
    renderer.update_terrain(world.terrain)
    cam = space.Camera(position=(-999.0, -1030.0, 36.0), yaw=0.0, pitch=-0.2)
    renderer.render(world, cam, size, target.draw_target, [],
                    SceneView(box_unit=1.8, show_all_names=show_all, labels_visible=labels))
    n = renderer.labels_drawn
    renderer.release()
    return n


def test_render_default_draws_only_text_labels():
    # the sign (name line), the chest (chat line) and the nicknamed object (name line); the tree gets none
    assert _frame() == 3


def test_render_show_all_adds_the_plain_names():
    assert _frame(show_all=True) == 5       # tree, sign, chest name + chat, rock nickname


def test_render_labels_hidden_with_the_hud():
    assert _frame(labels=False) == 0
