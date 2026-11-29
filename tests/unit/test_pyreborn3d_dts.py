"""The .dts reader. Files are built in code (no third-party fixture is copied into the repo)."""
import random
import struct
import time

import pytest

np = pytest.importorskip("numpy")

from pyreborn3d.content import dts  # noqa: E402
from pyreborn3d.content.dts import DtsError, load_dts, parse_dts  # noqa: E402


class Block:
    """The shape block's three streams, with the guard written the way the reader checks it."""

    def __init__(self):
        self.s32, self.s16, self.u8, self.guard = [], [], [], 0

    def i(self, *values):
        self.s32 += [struct.pack("<i", v) for v in values]

    def f(self, *values):
        self.s32 += [struct.pack("<f", v) for v in values]

    def h(self, *values):
        self.s16 += [struct.pack("<h", v) for v in values]

    def b(self, *values):
        self.u8 += [bytes([v]) for v in values]

    def g(self, bad=False):
        value = self.guard + (1 if bad else 0)
        self.i(struct.unpack("<i", struct.pack("<I", value & 0xFFFFFFFF))[0])
        self.h(struct.unpack("<h", struct.pack("<H", value & 0xFFFF))[0])
        self.b(value & 0xFF)
        self.guard += 1


def build(version=24, verts=((0, 0, 0), (1, 0, 0), (0, 1, 0), (1, 1, 0)), prims=None, indices=(0, 1, 2, 0, 1, 2, 3),
          materials=("grass",), mesh_type=0, bad_guard_at=None, translation=(0.0, 0.0, 0.0), quat=(0, 0, 0, 32767), names=0, details=1, chain=1):
    """A one-node, one-object, one-mesh shape. ``prims``: (start, count, material word) triples."""
    if prims is None:
        prims = [(0, 3, 0), (3, 4, 1 << 30)]          # a triangle list and a strip, both material 0
    w = Block()
    old = version < 23
    w.i(chain, 1, 0, 1, 0)                            # nodes, objects, decals, sub-shapes, IFL materials
    if version > 21:
        w.i(1, 1, 0, 0, 0)                            # rotations, translations, three scale counts
    else:
        w.i(chain + 1)                                # node states, the default pose included
    if version > 23:
        w.i(0)                                        # ground frames
    w.i(1, 0, 0, details, 1)                          # object states, decal states, triggers, details, meshes
    if old:
        w.i(0)                                        # skins
    w.i(names, 0, 0)                                  # names, smallest visible size and detail
    w.g()
    w.f(*([1.0] * 11))
    w.g()
    for k in range(chain):
        w.i(0, k - 1, 0, 0, 0)                        # node: name, parent, three links
    w.g()
    w.i(0, 1, 0, chain - 1, 0, 0)                     # object: name, meshes, first mesh, node, links
    w.g()
    w.g()                                             # decals
    w.g()                                             # IFL
    w.i(0, 0, 0)
    w.g()
    w.i(1, 1, 0)
    w.g()
    for _ in range(chain):
        w.h(*quat)
    for _ in range(chain):
        w.f(*translation)
    w.f(0.0, 0.0, 0.0)                                # skipped translations
    w.h(0, 0, 0, 0)                                   # skipped rotations
    w.g()
    if version > 21:
        w.g()
    if version > 23:
        w.g()
    w.i(0, 0, 0)                                      # object state
    w.g()
    w.g()
    w.g()
    for _ in range(details):
        w.i(0, 0, 0, 0, 0, 0, 0)                      # detail: name, sub-shape 0, object detail 0, size, three
        w.s32[-4] = struct.pack("<f", 1.0)
    w.g()
    w.i(mesh_type)
    w.g(bad=bad_guard_at == "mesh")
    w.i(1, 1, -1)
    w.f(*([0.0] * 10))
    w.i(len(verts))
    for v in verts:
        w.f(*v)
    w.i(len(verts))
    for k in range(len(verts)):
        w.f(k * 0.25, k * 0.5)
    for _ in verts:
        w.f(0.0, 0.0, 1.0)
    if version > 21:
        w.b(*([0] * len(verts)))
    w.i(len(prims))
    for start, count, _m in prims:
        w.h(start, count)
    for _s, _c, m in prims:
        w.i(struct.unpack("<i", struct.pack("<I", m & 0xFFFFFFFF))[0])
    w.i(len(indices))
    w.h(*indices)
    w.i(0)                                            # merge indices
    w.i(0, 0)
    w.g()
    w.g()                                             # after the meshes
    if old:
        w.b(*([0] * names))                           # one-byte names
        w.g()
        w.i(*([0] * details))                         # first skin of each detail
        w.i(*([0] * details))                         # number of skins
        w.g()
        w.g()
    s32 = b"".join(w.s32)
    s16 = b"".join(w.s16)
    s16 += b"\x00" * (-len(s16) % 4)
    s8 = b"".join(w.u8)
    s8 += b"\x00" * (-len(s8) % 4)
    words = (len(s32) + len(s16) + len(s8)) // 4
    start16 = len(s32) // 4
    start8 = start16 + len(s16) // 4
    out = struct.pack("<IIII", version, words, start16, start8) + s32 + s16 + s8
    out += struct.pack("<I", 0)                       # no sequences
    out += b"\x01" + struct.pack("<I", len(materials))
    for name in materials:
        out += bytes([len(name)]) + name.encode()
    out += struct.pack("<%dI" % len(materials), *([0] * len(materials)))
    return out


@pytest.mark.parametrize("version", [19, 20, 21, 22, 23, 24])
def test_every_supported_version_reads_the_triangle_list_and_strip(version):
    shape = parse_dts(build(version=version))
    assert [m.name for m in shape.materials] == ["grass"] and shape.materials[0].texture == "grass"
    assert shape.triangle_count == 3                      # one list triangle, two strip triangles
    part = shape.parts[0]
    assert part.positions.dtype == np.float32 and part.indices.dtype == np.uint32
    assert int(part.indices.max()) < len(part.positions)
    assert np.allclose(np.linalg.norm(part.normals, axis=1), 1.0, atol=1e-5)
    assert shape.bounds_min == (0.0, 0.0, 0.0) and shape.bounds_max == (1.0, 1.0, 0.0)


def test_node_translation_and_rotation_place_the_mesh():
    shape = parse_dts(build(translation=(5.0, 6.0, 7.0)))
    assert shape.bounds_min == (5.0, 6.0, 7.0) and shape.bounds_max == (6.0, 7.0, 7.0)
    # Torque stores the conjugate of the usual quaternion: (0, 0, s, c) turns x toward -y (a 90 degree clockwise turn)
    half = int(32767 * np.sqrt(0.5))
    turned = parse_dts(build(quat=(0, 0, half, half)))
    assert np.allclose(turned.bounds_min, (0.0, -1.0, 0.0), atol=1e-3)
    assert np.allclose(turned.bounds_max, (1.0, 0.0, 0.0), atol=1e-3)


def test_fan_and_no_material_and_unknown_material_prims():
    fan = parse_dts(build(prims=[(0, 4, 2 << 30)], indices=(0, 1, 2, 3)))
    assert fan.triangle_count == 2
    none = parse_dts(build(prims=[(0, 3, 0), (3, 3, 1 << 28)], indices=(0, 1, 2, 0, 2, 3)))
    assert none.triangle_count == 1 and none.dropped_faces == 1
    unknown = parse_dts(build(prims=[(0, 3, 5)], indices=(0, 1, 2)))
    assert unknown.empty and unknown.dropped_faces == 1


def test_degenerate_and_out_of_range_triangles_are_skipped():
    shape = parse_dts(build(prims=[(0, 9, 0)], indices=(0, 0, 1, 0, 1, 99, 0, 1, 2)))
    assert shape.triangle_count == 1
    assert parse_dts(build(prims=[(5, 9, 0)])).empty                 # a primitive past the index list


def test_refused_versions_decals_and_bad_guards():
    for version in (17, 18, 25, 255):
        data = bytearray(build())
        data[0] = version
        with pytest.raises(DtsError):
            parse_dts(bytes(data))
    with pytest.raises(DtsError):
        parse_dts(build(mesh_type=2))
    with pytest.raises(DtsError):
        parse_dts(build(mesh_type=9))
    with pytest.raises(DtsError):
        parse_dts(build(bad_guard_at="mesh"))
    assert load_dts(build(mesh_type=2)) is None and load_dts(b"") is None


def test_truncation_at_every_length_never_escapes():
    data = build()
    for cut in range(len(data)):
        try:
            parse_dts(data[:cut])
        except DtsError:
            pass
        load_dts(data[:cut])


def test_oversized_counts_and_vertex_caps():
    data = bytearray(build())
    struct.pack_into("<I", data, 4, 0x7FFFFFFF)                     # a block longer than the file
    with pytest.raises(DtsError):
        parse_dts(bytes(data))
    with pytest.raises(DtsError):
        parse_dts(b"\x00" * (dts.MAX_FILE_BYTES + 1))
    for bad in (1e30, float("nan"), float("inf")):
        with pytest.raises(DtsError):
            parse_dts(build(verts=[(bad, 0, 0)] * 4))


def test_seeded_fuzz_only_refuses():
    rng = random.Random(99)
    base = build()
    for i in range(600):
        data = bytearray(base)
        for _ in range(rng.randint(1, 6)):
            data[rng.randrange(len(data))] = rng.randrange(256)
        if i % 5 == 0:
            del data[rng.randrange(len(data)):]
        began = time.monotonic()
        try:
            parse_dts(bytes(data))
        except DtsError:
            pass
        assert time.monotonic() - began < 1.0


def test_time_bound():
    with pytest.raises(DtsError):
        parse_dts(build(prims=[(0, 3, 0)] * 300, indices=(0, 1, 2)), time_limit=-1.0)


def test_store_loads_a_dts_by_extension(tmp_path):
    pytest.importorskip("pygame")
    from pyreborn3d.content.assets import KIND_SHAPE, AssetStore
    (tmp_path / "Thing.dts").write_bytes(build())
    store = AssetStore(tmp_path)
    store.want(KIND_SHAPE, "thing.dts")
    (kind, key, result), = store.drain(10.0)
    store.close()
    assert (kind, key) == (KIND_SHAPE, "thing.dts") and result.triangle_count == 3
