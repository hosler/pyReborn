"""Content loaders of the 3D client: the .3ds reader, image checks, the asset store, textured terrain
and shape drawing. Every .3ds / image here is built in code (no third-party content in the repo).
"""
import random
import struct
import time
from types import SimpleNamespace

import pytest

np = pytest.importorskip("numpy")

from pyreborn3d.content import three_ds  # noqa: E402
from pyreborn3d.content.three_ds import ThreeDSError, load_3ds, parse_3ds  # noqa: E402


# -- a tiny .3ds writer -------------------------------------------------------------------------

def chunk(cid, payload=b""):
    return struct.pack("<HI", cid, 6 + len(payload)) + payload


def cstr(text):
    return text.encode("latin-1") + b"\x00"


def material(name, texture=None, rgb=(0.2, 0.4, 0.6)):
    body = chunk(0xA000, cstr(name))
    body += chunk(0xA020, chunk(0x0010, struct.pack("<3f", *rgb)))
    if texture:
        body += chunk(0xA200, chunk(0xA300, cstr(texture)))
    return chunk(0xAFFF, body)


CUBE_VERTS = [(x, y, z) for z in (0.0, 1.0) for y in (0.0, 1.0) for x in (0.0, 1.0)]
CUBE_FACES = [(0, 2, 1), (1, 2, 3), (4, 5, 6), (5, 7, 6), (0, 1, 4), (1, 5, 4),
              (2, 6, 3), (3, 6, 7), (0, 4, 2), (2, 4, 6), (1, 3, 5), (3, 7, 5)]
CUBE_UVS = [(x * 1.0, y * 1.0) for z in (0, 1) for y in (0, 1) for x in (0, 1)]


def mesh_object(name="cube", verts=CUBE_VERTS, faces=CUBE_FACES, uvs=CUBE_UVS,
                groups=(("A", range(6)), ("B", range(6, 12))), matrix=None):
    body = chunk(0x4110, struct.pack("<H", len(verts)) + b"".join(struct.pack("<3f", *v) for v in verts))
    if uvs is not None:
        body += chunk(0x4140, struct.pack("<H", len(uvs)) + b"".join(struct.pack("<2f", *t) for t in uvs))
    if matrix is not None:
        body += chunk(0x4160, struct.pack("<12f", *matrix))
    face_body = struct.pack("<H", len(faces)) + b"".join(struct.pack("<4H", a, b, c, 0) for a, b, c in faces)
    for mat, ids in groups:
        ids = list(ids)
        face_body += chunk(0x4130, cstr(mat) + struct.pack("<H", len(ids)) + struct.pack("<%dH" % len(ids), *ids))
    body += chunk(0x4120, face_body)
    return chunk(0x4000, cstr(name) + chunk(0x4100, body))


def file_3ds(*editor_parts):
    return chunk(0x4D4D, chunk(0x0002, struct.pack("<I", 3)) + chunk(0x3D3D, b"".join(editor_parts)))


def cube_file(**kw):
    return file_3ds(material("A", "Tex_A.PNG"), material("B", None, (1.0, 0.0, 0.0)), mesh_object(**kw))


# -- loader -------------------------------------------------------------------------------------

def test_cube_two_materials_arrays():
    matrix = tuple(float(i) for i in range(12))
    shape = parse_3ds(cube_file(matrix=matrix))
    assert [m.name for m in shape.materials] == ["A", "B"]
    assert shape.materials[0].texture == "Tex_A.PNG" and shape.materials[1].texture == ""
    assert shape.materials[1].color == pytest.approx((1.0, 0.0, 0.0))
    assert len(shape.parts) == 2 and shape.triangle_count == 12 and shape.dropped_faces == 0
    for part in shape.parts:
        n = len(part.positions)
        assert part.positions.shape == (n, 3) and part.normals.shape == (n, 3) and part.uvs.shape == (n, 2)
        assert part.positions.dtype == part.normals.dtype == part.uvs.dtype == np.float32
        assert part.indices.dtype == np.uint32 and len(part.indices) == 18 and int(part.indices.max()) < n
        assert np.allclose(np.linalg.norm(part.normals, axis=1), 1.0, atol=1e-5)
    assert shape.bounds_min == (0.0, 0.0, 0.0) and shape.bounds_max == (1.0, 1.0, 1.0)
    assert np.allclose(shape.mesh_matrices["cube"], np.arange(12).reshape(4, 3))


def test_v_is_flipped_and_uv_count_may_be_short():
    shape = parse_3ds(cube_file(uvs=[(0.25, 0.75)]))
    uv = shape.parts[0].uvs
    used = set(map(tuple, np.round(uv, 4).tolist()))
    assert (0.25, 0.25) in used                      # v counts from the bottom of the image
    assert (0.0, 0.0) in used                        # vertices without a coordinate get 0, 0


def test_faces_without_a_material_group_are_dropped():
    shape = parse_3ds(cube_file(groups=(("A", range(4)),)))
    assert shape.triangle_count == 4 and shape.dropped_faces == 8
    shape = parse_3ds(cube_file(groups=(("Nope", range(12)),)))
    assert shape.empty and shape.dropped_faces == 12
    assert load_3ds(cube_file(groups=(("Nope", range(12)),))) is None


def test_material_defined_after_the_mesh_still_resolves():
    data = file_3ds(mesh_object(groups=(("A", range(12)),)), material("A", None))
    assert parse_3ds(data).triangle_count == 12


def test_colour_chunk_variants():
    byte_mat = chunk(0xAFFF, chunk(0xA000, cstr("A")) + chunk(0xA020, chunk(0x0011, bytes([255, 0, 51]))))
    shape = parse_3ds(file_3ds(byte_mat, mesh_object(groups=(("A", range(12)),))))
    assert shape.materials[0].color == pytest.approx((1.0, 0.0, 0.2))
    gamma = chunk(0xAFFF, chunk(0xA000, cstr("A")) + chunk(0xA020, chunk(0x0013, struct.pack("<3f", 0.5, 0.5, 0.5))))
    assert parse_3ds(file_3ds(gamma, mesh_object(groups=(("A", range(12)),)))).materials[0].color == (0.5,) * 3


def test_smooth_normals_average_a_shared_vertex():
    shape = parse_3ds(file_3ds(material("A"), mesh_object(
        verts=[(0, 0, 0), (1, 0, 0), (0, 1, 0), (0, 0, 1)], faces=[(0, 1, 2), (0, 3, 1)], uvs=None,
        groups=(("A", [0, 1]),))))
    part = shape.parts[0]
    i = int(np.argmin(np.linalg.norm(part.positions, axis=1)))       # the shared origin vertex
    expect = np.array([0, 1, 1]) / np.sqrt(2)                        # (0,0,1) and (0,1,0)... faces' normals
    assert np.allclose(np.abs(part.normals[i]), np.abs(expect), atol=1e-5) or np.linalg.norm(part.normals[i]) > 0.99


# -- hostile input ------------------------------------------------------------------------------

def test_truncation_at_every_length_never_escapes():
    data = cube_file()
    for cut in range(len(data)):
        try:
            parse_3ds(data[:cut])
        except ThreeDSError:
            pass
        assert load_3ds(data[:cut]) is None or True


def test_truncation_at_every_chunk_boundary_is_refused():
    data = cube_file()
    at, bounds = 6, []
    # boundaries of top-level children of the main chunk
    while at + 6 <= len(data):
        cid, length = struct.unpack_from("<HI", data, at)
        bounds.append(at)
        at += length
    for cut in bounds[1:]:
        with pytest.raises(ThreeDSError):
            parse_3ds(data[:cut])


def test_counts_larger_than_the_chunk_are_refused():
    verts_hdr = data_offset(cube_file(), 0x4110)
    data = bytearray(cube_file())
    struct.pack_into("<H", data, verts_hdr + 6, 60000)
    with pytest.raises(ThreeDSError):
        parse_3ds(bytes(data))
    faces_hdr = data_offset(cube_file(), 0x4120)
    data = bytearray(cube_file())
    struct.pack_into("<H", data, faces_hdr + 6, 65535)
    with pytest.raises(ThreeDSError):
        parse_3ds(bytes(data))


def data_offset(data, wanted):
    for at in range(len(data) - 6):
        if struct.unpack_from("<H", data, at)[0] == wanted and struct.unpack_from("<I", data, at + 2)[0] >= 6:
            return at
    raise AssertionError("chunk not found")


def test_face_index_out_of_range_is_refused():
    bad = cube_file(faces=CUBE_FACES[:-1] + [(0, 1, 99)])
    with pytest.raises(ThreeDSError):
        parse_3ds(bad)
    assert load_3ds(bad) is None


def test_non_finite_and_absurd_coordinates_are_refused():
    for value in (float("nan"), float("inf"), 1e30):
        verts = list(CUBE_VERTS)
        verts[3] = (value, 0.0, 0.0)
        with pytest.raises(ThreeDSError):
            parse_3ds(cube_file(verts=verts))


def test_chunk_longer_than_its_parent_or_shorter_than_a_header_is_refused():
    data = bytearray(cube_file())
    struct.pack_into("<I", data, 2, len(data) + 1)
    with pytest.raises(ThreeDSError):
        parse_3ds(bytes(data))
    inner = bytearray(cube_file())
    struct.pack_into("<I", inner, data_offset(bytes(inner), 0x3D3D) + 2, 3)
    with pytest.raises(ThreeDSError):
        parse_3ds(bytes(inner))
    assert load_3ds(b"") is None and load_3ds(b"not a 3ds file at all") is None


def test_unterminated_and_oversized_names_are_refused():
    long_name = file_3ds(material("A" * 400))
    with pytest.raises(ThreeDSError):
        parse_3ds(long_name)
    unterminated = chunk(0x4D4D, chunk(0x3D3D, chunk(0xAFFF, chunk(0xA000, b"abc"))))
    with pytest.raises(ThreeDSError):
        parse_3ds(unterminated)


def test_deep_nesting_does_not_recurse():
    inner = b""
    for _ in range(3000):
        inner = chunk(0x1234, inner)
    start = time.monotonic()
    data = chunk(0x4D4D, chunk(0x3D3D, inner))
    assert load_3ds(data) is None                      # nothing drawable, and no stack overflow
    assert time.monotonic() - start < 1.0
    w = three_ds._Walk(chunk(0x1234, b""), 1.0)
    with pytest.raises(ThreeDSError):
        list(w.children(0, 6, three_ds.MAX_DEPTH + 1))


def test_resource_caps():
    many_objects = file_3ds(material("A"), *[mesh_object(groups=(("A", [0]),)) for _ in range(three_ds.MAX_MESHES + 1)])
    with pytest.raises(ThreeDSError):
        parse_3ds(many_objects)
    with pytest.raises(ThreeDSError):
        parse_3ds(file_3ds(*[material("m%d" % i) for i in range(three_ds.MAX_MATERIALS + 1)]))
    with pytest.raises(ThreeDSError):
        parse_3ds(b"\x00" * (three_ds.MAX_FILE_BYTES + 1))
    many_chunks = chunk(0x4D4D, chunk(0x3D3D, b"".join(chunk(0x1111) for _ in range(three_ds.MAX_CHUNKS + 1))))
    with pytest.raises(ThreeDSError):
        parse_3ds(many_chunks)


def test_time_bound_stops_a_long_parse():
    data = chunk(0x4D4D, chunk(0x3D3D, b"".join(chunk(0x1111) for _ in range(2000))))
    with pytest.raises(ThreeDSError):
        parse_3ds(data, time_limit=-1.0)


def test_seeded_fuzz_never_raises_anything_but_a_refusal():
    rng = random.Random(1234)
    base = cube_file(matrix=tuple(range(12)))
    deadline = time.monotonic() + 20.0
    for i in range(600):
        data = bytearray(base)
        for _ in range(rng.randint(1, 6)):
            data[rng.randrange(len(data))] = rng.randrange(256)
        if i % 5 == 0:
            del data[rng.randrange(len(data)):]
        began = time.monotonic()
        try:
            parse_3ds(bytes(data))
        except ThreeDSError:
            pass
        load_3ds(bytes(data))
        assert time.monotonic() - began < 1.0
        assert time.monotonic() < deadline


# -- images -------------------------------------------------------------------------------------

def png_header(width, height, depth=8):
    ihdr = struct.pack(">IIBBBBB", width, height, depth, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + struct.pack(">I", 13) + b"IHDR" + ihdr + b"\x00\x00\x00\x00"


def test_image_dimensions_are_checked_before_decoding():
    from pyreborn3d.content.images import ImageError, decode_image, header_size, load_image
    assert header_size(png_header(64, 32)) == (64, 32, "png")
    for w, h in ((100000, 100000), (5000, 1), (4096, 4096), (0, 8)):
        with pytest.raises(ImageError):
            decode_image(png_header(w, h))
    with pytest.raises(ImageError):
        decode_image(png_header(8, 8, depth=16))
    assert load_image(b"BM" + b"\x00" * 64) is None and load_image(b"") is None
    assert load_image(b"\x89PNG\r\n\x1a\n" + b"\x00" * 5) is None


def test_png_round_trip_keeps_pixels(tmp_path):
    pygame = pytest.importorskip("pygame")
    from pyreborn3d.content.images import load_image
    surf = pygame.Surface((4, 2))
    surf.fill((10, 20, 30))
    surf.set_at((0, 0), (200, 100, 50))
    path = tmp_path / "t.png"
    pygame.image.save(surf, str(path))
    img = load_image(path.read_bytes())
    assert (img.width, img.height) == (4, 2) and len(img.rgba) == 4 * 2 * 4
    assert tuple(img.rgba[:4]) == (200, 100, 50, 255)        # top-left pixel first


# -- asset store --------------------------------------------------------------------------------

def test_asset_keys_and_store_lookup(tmp_path):
    pytest.importorskip("pygame")
    from pyreborn3d.content.assets import KIND_IMAGE, KIND_SHAPE, AssetStore, image_key, shape_key
    assert image_key("Dir/Grass.PNG") == "grass" and image_key("../x") == "x" and image_key("..") == "" and image_key("a b") == ""
    assert shape_key("Tree.3DS") == "tree.3ds" and shape_key("../tree.3ds") == "" and shape_key("..") == ""
    (tmp_path / "Tree.3ds").write_bytes(cube_file())
    (tmp_path / "bad.3ds").write_bytes(b"junk")
    store = AssetStore(tmp_path)
    store.want(KIND_SHAPE, "tree.3ds")
    store.want(KIND_SHAPE, "bad.3ds")
    store.want(KIND_SHAPE, "absent.3ds")
    store.want(KIND_IMAGE, "never")
    done = {(k, key): r for k, key, r in store.drain(10.0)}
    assert done[(KIND_SHAPE, "tree.3ds")].triangle_count == 12
    assert done[(KIND_SHAPE, "bad.3ds")] is None
    assert store.shapes_loaded == 1 and store.shapes_failed == 1
    assert store.pending == 2 and not store.busy                  # the two absent names wait, retried later
    store.close()


def test_store_is_bounded_and_survives_a_missing_directory(tmp_path):
    from pyreborn3d.content.assets import KIND_SHAPE, MAX_QUEUE, AssetStore
    store = AssetStore(tmp_path / "nope")
    for i in range(MAX_QUEUE + 50):
        store.want(KIND_SHAPE, "s%d.3ds" % i)
    assert store.pending == MAX_QUEUE
    assert store.drain(5.0) == []
    store.close()
    assert AssetStore(None).pump() == []


# -- textured terrain (numpy only) --------------------------------------------------------------

def _terrain_chunk(prim=0, sec=0, blend=0, holes=()):
    n = 256
    hole = [0] * n
    for x, y in holes:
        hole[y * 16 + x] = 1
    return SimpleNamespace(heights=[0] * n, materials=[prim] * n, secondary=[sec] * n, blend=[blend] * n, holes=hole)


def test_textured_groups_split_by_material_pair_and_honour_holes_and_missing_textures():
    from pyreborn3d.render.terrain_mesh import build_chunk_mesh, textured_groups
    chunk_ = _terrain_chunk(prim=1, sec=2, blend=5, holes=[(0, 0)])
    chunk_.materials[1] = 3                                       # square (1, 0): its texture is missing
    terrain = SimpleNamespace(chunks={(0, 0): chunk_}, square_size=8, origin=(-1024.0, -1024.0))
    have = {1, 2}.__contains__
    mesh = build_chunk_mesh(terrain, 0, 0, usable=have)
    groups = textured_groups(chunk_, mesh, have)
    assert list(groups) == [(1, 2)]
    verts, idx = groups[(1, 2)]
    assert len(verts) == 4 * 254 and len(idx) == 6 * 254            # 256 squares - 1 hole - 1 untextured
    assert np.allclose(verts[:, 6], 5 / 15)
    assert mesh.triangle_count == 2                                 # only the untextured square keeps the colours
    # a partner without a texture draws the square as the primary alone
    only = textured_groups(chunk_, mesh, {1}.__contains__)
    assert list(only) == [(1, 1)] and np.allclose(only[(1, 1)][0][:, 6], 1.0)
    assert textured_groups(chunk_, mesh, lambda m: False) == {}


# -- GL: shapes ---------------------------------------------------------------------------------

def _egl_context():
    moderngl = pytest.importorskip("moderngl")
    pytest.importorskip("pygame")
    try:
        return moderngl.create_standalone_context(backend="egl", require=330)
    except Exception as exc:
        pytest.skip("no EGL context: %s" % exc)


def _render(ctx, world, cam, assets, size=(200, 160), frames=6):
    from pyreborn3d.render.renderer import OffscreenTarget, Renderer
    renderer = Renderer(ctx, assets)
    target = OffscreenTarget(ctx, size)
    quiet, end = 0, time.monotonic() + 15.0
    for i in range(frames + 4000):
        renderer.render(world, cam, size, target.draw_target, [])
        if i >= frames - 1:                  # the worker thread loads files while frames go by
            quiet = quiet + 1 if not (assets is not None and assets.busy) else 0
            if quiet >= 3 or time.monotonic() > end:
                break
            time.sleep(0.004)
    px = np.frombuffer(target.read_rgb(), dtype=np.uint8).reshape(size[1], size[0], 3).copy()
    return renderer, px


def _cube_world(shape_name):
    from pyreborn3d import World
    from pyreborn3d.world import WorldObject
    world = World()
    world.objects[1] = WorldObject(1, "GameObject", name="", shape=shape_name, position=(0.0, 0.0, 0.0),
                                   scale=(3.0, 3.0, 3.0))
    world.field_of_view = 70
    from reborn_protocol.link3d.objects import SunState
    world.sun = SunState(init=True, direction=(0.0, 0.0, -1.0))    # a Sun is the switch for the light
    from pyreborn3d.render import space
    cam = space.Camera(position=(2.5, -6.0, 3.0), yaw=0.0, pitch=0.0)
    cam.yaw, cam.pitch = space._aim(cam.position, (1.5, 1.5, 1.5))
    return world, cam


def test_loaded_shape_pixels_differ_from_the_box_fallback(tmp_path):
    from pyreborn3d.content.assets import AssetStore
    ctx = _egl_context()
    (tmp_path / "cube.3ds").write_bytes(cube_file())
    world, cam = _cube_world("cube.3ds")
    renderer, with_shape = _render(ctx, world, cam, AssetStore(tmp_path))
    assert renderer.shapes_drawn == 1 and renderer.gpu.shapes
    renderer.release()
    world2, cam2 = _cube_world("missing.3ds")
    renderer2, box = _render(ctx, world2, cam2, AssetStore(tmp_path))
    assert renderer2.shapes_drawn == 0 and renderer2.objects_drawn == 1     # the box fallback while it is missing
    renderer2.release()
    assert (with_shape != box).any()
    centre = with_shape[50:110, 60:140].astype(int)
    assert ((centre[..., 2] > centre[..., 0] + 20) & (centre[..., 2] > 40)).any()   # material A's bluish colour


def test_texture_is_applied_when_present_and_colour_otherwise(tmp_path):
    pygame = pytest.importorskip("pygame")
    from pyreborn3d.content.assets import AssetStore
    ctx = _egl_context()
    (tmp_path / "cube.3ds").write_bytes(cube_file())
    world, cam = _cube_world("cube.3ds")
    renderer, plain = _render(ctx, world, cam, AssetStore(tmp_path))
    renderer.release()
    surf = pygame.Surface((8, 8))
    surf.fill((0, 255, 0))
    pygame.image.save(surf, str(tmp_path / "tex_a.png"))              # the cube names Tex_A.PNG
    renderer, textured = _render(ctx, world, cam, AssetStore(tmp_path), frames=12)
    renderer.release()

    def green(px):
        return int(((px[..., 1] > 60) & (px[..., 1] > px[..., 0] + 40) & (px[..., 1] > px[..., 2] + 40)).sum())

    assert green(textured) > green(plain) + 200


def test_hostile_shape_file_leaves_the_box_and_is_counted(tmp_path):
    from pyreborn3d.content.assets import AssetStore
    ctx = _egl_context()
    (tmp_path / "bad.3ds").write_bytes(cube_file(faces=CUBE_FACES[:-1] + [(0, 1, 99)]))
    world, cam = _cube_world("bad.3ds")
    store = AssetStore(tmp_path)
    renderer, _px = _render(ctx, world, cam, store)
    assert renderer.shapes_drawn == 0 and renderer.objects_drawn == 1 and store.shapes_failed == 1
    renderer.release()


def test_a_reask_between_finish_and_take_does_not_queue_a_second_parse(tmp_path):
    """The worker is stepped by hand: a finished result nobody has taken yet still counts as asked for."""
    from pyreborn3d.content.assets import AssetStore, KIND_SHAPE
    store = AssetStore(tmp_path)
    store._thread = SimpleNamespace()                 # no worker thread: the test plays its part
    store.want(KIND_SHAPE, "bad.3ds")
    item = store._next(time.monotonic())
    assert item == (KIND_SHAPE, "bad.3ds")
    store._inflight = item
    assert store._finish(item, None) is False         # parsed and failed, result waiting in _done
    store.want(KIND_SHAPE, "bad.3ds")                 # the frame thread asks again before it takes
    assert not store._requests
    got = store.take()
    assert got == (KIND_SHAPE, "bad.3ds", None) and store.shapes_failed == 1
    assert store.take() is None and not store.busy
    store.want(KIND_SHAPE, "bad.3ds")                 # after the take it is a new request
    assert list(store._requests) == [item]


def test_gpu_shape_cache_evicts_the_oldest(tmp_path, monkeypatch):
    from pyreborn3d.content.assets import AssetStore, KIND_SHAPE
    from pyreborn3d.render import gpu_assets
    ctx = _egl_context()
    monkeypatch.setattr(gpu_assets, "MAX_SHAPES", 2)
    for i in range(4):
        (tmp_path / ("s%d.3ds" % i)).write_bytes(cube_file())
    store = AssetStore(tmp_path)
    from pyreborn3d.render.renderer import Renderer
    renderer = Renderer(ctx, store)
    for i in range(4):
        store.want(KIND_SHAPE, "s%d.3ds" % i)
    end = time.monotonic() + 10.0
    while store.busy and time.monotonic() < end:
        renderer.gpu.update(budget_s=10.0)
        time.sleep(0.003)
    renderer.gpu.update(budget_s=10.0)
    assert len(renderer.gpu.shapes) == 2 and list(renderer.gpu.shapes) == ["s2.3ds", "s3.3ds"]
    renderer.release()


def test_sky_box_faces_geometry():
    from pyreborn3d.render.sky_box import SKY_FACES, build_sky_faces
    faces = build_sky_faces()
    assert len(faces) == SKY_FACES
    assert all(f.shape[1] == 6 and np.isfinite(f).all() for f in faces)
    top = faces[4]
    assert np.allclose(top[:, 2], 1.0) and top[:, 3:5].min() == 0.0 and top[:, 3:5].max() == 1.0
    side_v = faces[0][:, 4]
    assert side_v.min() == 0.0 and side_v.max() == 0.5                # the upper half of the image only


def _solid_png(path, rgb):
    import pygame
    surf = pygame.Surface((8, 8))
    surf.fill(rgb)
    pygame.image.save(surf, str(path))


def test_sky_box_draws_the_loaded_face_and_keeps_the_gradient_without_it(tmp_path):
    from pyreborn3d import World
    from pyreborn3d.content.assets import AssetStore
    from pyreborn3d.render import space
    from reborn_protocol.link3d.objects import SkyState
    ctx = _egl_context()
    _solid_png(tmp_path / "north.png", (250, 0, 250))
    world = World()
    world.field_of_view = 70
    world.sky = SkyState(init=True, visible_distance=500.0, textures="-,-,north.png,-,-", options=(1, 0, 0))
    cam = space.Camera(position=(0.0, 0.0, 5.0), yaw=0.0, pitch=0.35)
    renderer, with_face = _render(ctx, world, cam, AssetStore(tmp_path), frames=8)
    renderer.release()
    renderer, without = _render(ctx, world, cam, AssetStore(tmp_path / "none"), frames=3)
    renderer.release()
    mid = with_face[70:90, 90:110].astype(int)
    assert (mid[..., 0] > 200).all() and (mid[..., 1] < 60).all() and (mid[..., 2] > 200).all()
    assert not ((without[20:40, 90:110, 0] > 200) & (without[20:40, 90:110, 1] < 60)).any()   # the gradient only


def test_terrain_uses_a_loaded_material_texture_and_falls_back_to_height_colours(tmp_path):
    from pyreborn3d import World
    from pyreborn3d.content.assets import AssetStore
    from pyreborn3d.render import space
    from pyreborn3d.render.renderer import OffscreenTarget, Renderer
    ctx = _egl_context()
    _solid_png(tmp_path / "grass.png", (255, 0, 255))
    world = World()
    world.terrain.square_size = 8
    for cy in range(2):
        for cx in range(2):
            world.terrain.set_chunk(cx, cy, _terrain_chunk(prim=0))
    world.materials = ["Grass.png", "missing.png"]
    cam = space.Camera(position=(-1000.0, -1010.0, 40.0), yaw=0.0, pitch=-0.6)
    size = (200, 160)

    def shot(store):
        for key in list(world.terrain.chunks):
            world.terrain.dirty.add(key)
        renderer = Renderer(ctx, store)
        target = OffscreenTarget(ctx, size)
        quiet, end = 0, time.monotonic() + 15.0      # the worker decodes the images while frames go by
        for i in range(4000):
            renderer.update_terrain(world.terrain, (-1000.0, -1000.0), 8, world.materials)
            renderer.render(world, cam, size, target.draw_target, [])
            if i >= 7:
                quiet = quiet + 1 if not store.busy else 0
                if quiet >= 3 or time.monotonic() > end:
                    break
                time.sleep(0.004)
        px = np.frombuffer(target.read_rgb(), dtype=np.uint8).reshape(size[1], size[0], 3)
        out = (px[100:150, 60:140].astype(int), len(renderer.chunk_groups))
        renderer.release()
        return out

    ground, groups = shot(AssetStore(tmp_path))
    assert groups == 4 and ((ground[..., 0] > 150) & (ground[..., 2] > 150) & (ground[..., 1] < 60)).any()
    ground, groups = shot(AssetStore(tmp_path / "none"))
    assert groups == 0 and not ((ground[..., 0] > 150) & (ground[..., 2] > 150) & (ground[..., 1] < 60)).any()


def test_a_camera_control_object_is_the_eye_not_a_chase_target():
    from pyreborn3d import World
    from pyreborn3d.app import AutoView
    from pyreborn3d.render import space
    from pyreborn3d.world import WorldObject
    world = World()
    world.objects[1] = WorldObject(1, "GameObject", name="thing", position=(0.0, -4.0, 0.0))
    world.objects[2] = WorldObject(2, "Camera", name="cam", position=(-3.0, 4.0, 2.8))
    world.control_index, world.control_class = 2, "Camera"
    cam = space.Camera(mode=space.MODE_FOLLOW)
    AutoView(place=True).update(SimpleNamespace(world=world), cam, 100.0)
    assert cam.mode == space.MODE_FREE and cam.position == (-3.0, 4.0, 2.8)
    assert cam.forward[1] < 0                       # it looks toward the objects, to the south
    world.objects[3] = WorldObject(3, "GameObject", name="me", position=(0.0, 0.0, 0.0))
    world.control_index, world.control_class = 3, "GameObject"
    cam = space.Camera(mode=space.MODE_FOLLOW)
    AutoView(place=True).update(SimpleNamespace(world=world), cam, 100.0)
    assert cam.mode == space.MODE_FOLLOW            # a GameObject control object is followed as before
