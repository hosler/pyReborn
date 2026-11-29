"""Textures that a downloaded shape names: how the names are cleaned, bounded and requested, how a late
arrival is picked up, and the skin rule. Every .3ds here is built in code.
"""
import struct
import time

import pytest

np = pytest.importorskip("numpy")
pytest.importorskip("reborn_protocol.link3d")

from reborn_protocol.link3d.objects import GameObjectState  # noqa: E402

from pyreborn3d import Session3D  # noqa: E402
from pyreborn3d.content import assets as assets_mod  # noqa: E402
from pyreborn3d.content.assets import (MAX_TEXTURES_PER_SHAPE, AssetStore, shape_texture_names,  # noqa: E402
                                       texture_request_name)
from pyreborn3d.content.three_ds import load_3ds  # noqa: E402
from pyreborn3d.session import MAX_ASSET_NAMES  # noqa: E402

from .test_pyreborn3d import FakeClient, Ticker  # noqa: E402
from .test_pyreborn3d_content import (CUBE_FACES, CUBE_VERTS, _cube_world, _egl_context, chunk, cstr,  # noqa: E402
                                      file_3ds, material, mesh_object)


def shape_with(textures, groups=None):
    """A .3ds whose materials carry ``textures`` (names are raw bytes-as-latin-1 text), each used by a
    twelve-face cube split evenly (or by ``groups``)."""
    mats = [material("m%d" % i, t) for i, t in enumerate(textures)]
    if groups is None:
        groups = [("m%d" % i, [i % 12]) for i in range(len(textures))]
    return file_3ds(*mats, mesh_object(groups=groups))


# -- names from inside a file ---------------------------------------------------------------------

@pytest.mark.parametrize("raw", ["a/b.png", "a\\b.png", "../x.png", "..\\x", "a..b.png", "..", "tex\x01.png",
                                 "tex\x00.png", "te\nx.png", "x" * 200 + ".png", "c:evil.png", "a b.png",
                                 "café.png", "", "   ", ".png", "tex,tex.png"])
def test_hostile_texture_names_are_refused(raw):
    assert texture_request_name(raw) == ""


def test_texture_names_reduce_to_the_bare_lower_cased_stem():
    assert texture_request_name("C6CYN.PNG") == "c6cyn"
    assert texture_request_name(" Kmbdfe3b.png ") == "kmbdfe3b"
    assert texture_request_name("grass") == "grass"
    assert texture_request_name(None) == "" and texture_request_name(5) == ""


def test_shape_names_are_deduped_biggest_part_first_and_capped():
    # material 0 has one face, material 1 has six, material 2 repeats material 1's name, 3 is unused
    data = file_3ds(material("a", "Small.png"), material("b", "Big.PNG"), material("c", "big.png"),
                    material("d", "Unused.png"),
                    mesh_object(groups=[("a", [0]), ("b", range(1, 7)), ("c", [7])]))
    shape = load_3ds(data)
    assert shape is not None
    assert shape_texture_names(shape) == ["big", "small"]
    faces = (CUBE_FACES * 17)[:200]
    many = load_3ds(file_3ds(*[material("m%d" % i, "t%03d.png" % i) for i in range(200)],
                             mesh_object(faces=faces, uvs=None, groups=[("m%d" % i, [i]) for i in range(200)])))
    assert many is not None and len(shape_texture_names(many)) == MAX_TEXTURES_PER_SHAPE


def test_hostile_names_in_a_shape_file_never_reach_the_request_list():
    shape = load_3ds(shape_with(["../../etc/passwd", "ok.png", "a/b.png", "x" * 200 + ".png", "ok.png",
                                 "bad\x07.png"], groups=[("m%d" % i, [i]) for i in range(6)]))
    assert shape is not None
    assert shape_texture_names(shape) == ["ok"]


def test_ten_thousand_distinct_names_in_one_file_load_nothing_and_ask_for_nothing():
    mats = b"".join(material("m%d" % i, "t%05d.png" % i) for i in range(10_000))
    data = file_3ds(mats, mesh_object(groups=[("m0", [0])]))
    assert load_3ds(data) is None            # over the material cap: the shape is refused outright


# -- session requests -----------------------------------------------------------------------------

def logged_in_session():
    s = Session3D("127.0.0.1", 1, clock=Ticker())
    s.client = FakeClient("127.0.0.1", 1)
    s.client.server_refused = lambda name: name in s.client.refused
    s.client.refused = set()
    s.client.files = set()
    s.client.has_file = lambda name: name in s.client.files
    s.tcp_logged_in = True
    return s


def pump_all(s, rounds=400):
    for _ in range(rounds):
        s._pump_assets()
        s.client.pending.clear()          # the answer came back
        s.client.pending_cleared = True


def test_one_shape_asks_for_at_most_32_textures_even_when_handed_thousands():
    s = logged_in_session()
    s.want_textures("t%05d" % i for i in range(10_000))
    pump_all(s)
    assert len(s.client.requested) == MAX_TEXTURES_PER_SHAPE
    assert all(n.startswith("t") for n in s.client.requested)


def test_names_are_cleaned_deduped_and_requested_as_stems():
    s = logged_in_session()
    s.want_textures(["Grass.PNG", "grass", "../x", "a/b", "sky\x01", "Stone.JPG"])
    pump_all(s)
    assert s.client.requested == ["grass", "stone"]
    s.want_textures(["GRASS.png"])
    pump_all(s)
    assert s.client.requested == ["grass", "stone"]


def test_session_wide_name_cap_bounds_all_shapes_together():
    s = logged_in_session()
    for shape in range(100):
        s.want_textures("s%03d_t%02d" % (shape, i) for i in range(MAX_TEXTURES_PER_SHAPE))
    pump_all(s, rounds=1000)
    assert len(s.client.requested) <= MAX_ASSET_NAMES and len(s.assets_wanted) <= MAX_ASSET_NAMES


def test_refusals_are_remembered_and_never_asked_again():
    s = logged_in_session()
    s.want_textures(["gone", "here"])
    s._pump_assets()
    assert s.client.requested == ["gone", "here"]
    s.client.pending.clear()
    s.client.refused.add("gone")
    s.client.files.add("here")
    s._pump_assets()
    assert s.textures_refused == {"gone"} and s.textures_received == {"here"}
    s.want_textures(["gone", "here"])
    pump_all(s)
    assert s.client.requested == ["gone", "here"]
    assert s.stats()["textures_requested"] == 2 and s.stats()["textures_refused"] == 1


def test_a_request_nobody_answers_stops_blocking_the_window():
    clock = Ticker()
    s = logged_in_session()
    s.clock = clock
    s.want_textures(["t%d" % i for i in range(8)])
    s._pump_assets()
    assert len(s.client.requested) == 4          # four on the wire, the others wait
    clock.t += 1000.0                             # the pending names never clear
    s._pump_assets()
    assert len(s.client.requested) == 8


def test_a_skin_is_not_requested_for_a_3ds_shape_but_is_for_others():
    s = logged_in_session()
    s._note_state_assets(GameObjectState(name="a", shape="Child.3ds", skin="Skin3ds.png"))
    s._note_state_assets(GameObjectState(name="b", shape="tree.dts", skin="skindts.png"))
    assert "Skin3ds.png" not in s.assets_wanted and "skindts.png" in s.assets_wanted
    assert "Child.3ds" in s.assets_wanted and "tree.dts" in s.assets_wanted


# -- late arrival ---------------------------------------------------------------------------------

def test_store_finds_an_image_that_arrives_after_it_was_first_looked_for(tmp_path):
    pygame = pytest.importorskip("pygame")
    store = AssetStore(tmp_path)
    try:
        store.want("image", "late")
        time.sleep(0.2)
        assert store.take() is None                    # not on disk: missing, not failed
        surf = pygame.Surface((4, 4))
        surf.fill((0, 255, 0))
        pygame.image.save(surf, str(tmp_path / "late.png"))
        got, end = None, time.monotonic() + 8.0
        while got is None and time.monotonic() < end:
            store.want("image", "late")                # the renderer re-asks every frame
            got = store.take()
            time.sleep(0.02)
        assert got is not None and got[:2] == ("image", "late") and got[2] is not None
        assert store.images_failed == 0
    finally:
        store.close()


def test_a_loaded_shape_picks_up_a_late_texture_without_reloading(tmp_path):
    pygame = pytest.importorskip("pygame")
    from pyreborn3d.render.renderer import OffscreenTarget, Renderer
    ctx = _egl_context()
    (tmp_path / "cube.3ds").write_bytes(file_3ds(material("A", "Late_Tex.PNG"), material("B"), mesh_object()))
    world, cam = _cube_world("cube.3ds")
    store = AssetStore(tmp_path)
    renderer = Renderer(ctx, store)
    asked = []
    renderer.gpu.texture_sink = asked.append
    size = (200, 160)
    target = OffscreenTarget(ctx, size)

    def frames(count, until=None):
        for _ in range(count):
            renderer.render(world, cam, size, target.draw_target, [])
            if until is not None and until():
                break
            time.sleep(0.01)
        return np.frombuffer(target.read_rgb(), dtype=np.uint8).reshape(size[1], size[0], 3).copy()

    def green(px):
        return int(((px[..., 1] > 60) & (px[..., 1] > px[..., 0] + 40) & (px[..., 1] > px[..., 2] + 40)).sum())

    try:
        plain = frames(800, until=lambda: "cube.3ds" in renderer.gpu.shapes)
        shape_gl = renderer.gpu.shapes["cube.3ds"]
        assert asked == [["late_tex"]]                          # the shape's texture was reported once
        surf = pygame.Surface((8, 8))
        surf.fill((0, 255, 0))
        pygame.image.save(surf, str(tmp_path / "late_tex.png"))   # what the session's download would write
        textured = frames(1500, until=lambda: renderer.gpu.textures.get("late_tex") is not None)
        textured = frames(10)
        assert renderer.gpu.shapes["cube.3ds"] is shape_gl and store.shapes_loaded == 1   # no reload
        assert green(textured) > green(plain) + 200
    finally:
        renderer.release()


def test_refused_texture_is_not_looked_for_again(tmp_path):
    from pyreborn3d.render.renderer import Renderer
    ctx = _egl_context()
    store = AssetStore(tmp_path)
    renderer = Renderer(ctx, store)
    try:
        renderer.gpu.refused_textures.add("nope")
        assert renderer.gpu.texture("nope.png") is None
        assert store.pending == 0
        assert renderer.gpu.texture("other.png") is None and store.pending == 1
    finally:
        renderer.release()
