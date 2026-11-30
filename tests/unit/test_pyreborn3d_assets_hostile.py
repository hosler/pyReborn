"""Hostile shape and image files: large structured inputs with wall-time bounds, and the asset worker.

The seeded byte fuzzes elsewhere mutate a 300-byte file and never reach the heavy loops. These
generators build big files shaped to reach them: many meshes, many one-face material groups, long
name tables, hundreds of thousands of detail levels, absurd node placements, JPEG marker floods.
"""
import os
import struct
import sys
import threading
import time
from pathlib import Path

import pytest

np = pytest.importorskip("numpy")
sys.path.insert(0, str(Path(__file__).parent))

from pyreborn3d.content import assets, dts, images, three_ds  # noqa: E402
from pyreborn3d.content.assets import KIND_IMAGE, KIND_SHAPE, AssetStore  # noqa: E402
from pyreborn3d.content.dts import DtsError, load_dts, parse_dts  # noqa: E402
from pyreborn3d.content.three_ds import ThreeDSError, load_3ds, parse_3ds  # noqa: E402
from test_pyreborn3d_content import chunk, cstr, cube_file, file_3ds, material, mesh_object  # noqa: E402
from test_pyreborn3d_dts import build  # noqa: E402

SLACK_S = 0.6                                     # allowed over the parse limit (granularity and a busy machine)


# -- generators ---------------------------------------------------------------------------------

def many_groups_3ds(meshes=60, groups=256, materials=256):
    """meshes x groups single-face material groups: 15,360 parts before merging (about 350 KB)."""
    def mesh(index):
        v = chunk(0x4110, struct.pack("<H", 3) + struct.pack("<9f", 0, 0, 0, 1, 0, 0, 0, 1, 0))
        f = struct.pack("<H", groups) + b"".join(struct.pack("<4H", 0, 1, 2, 0) for _ in range(groups))
        for k in range(groups):
            f += chunk(0x4130, cstr("m%d" % (k % materials)) + struct.pack("<HH", 1, k))
        return chunk(0x4000, cstr("o%d" % index) + chunk(0x4100, v + chunk(0x4120, f)))
    return file_3ds(*[material("m%d" % i) for i in range(materials)], *[mesh(i) for i in range(meshes)])


def many_meshes_3ds(count=three_ds.MAX_MESHES):
    return file_3ds(material("A"), *[mesh_object(groups=(("A", [0]),), faces=[(0, 1, 2)], verts=[(0, 0, 0), (1, 0, 0), (0, 1, 0)],
                                                 uvs=None) for _ in range(count)])


def deep_nesting_3ds(depth=3000):
    inner = b""
    for _ in range(depth):
        inner = chunk(0x1234, inner)
    return chunk(0x4D4D, chunk(0x3D3D, inner))


def chunk_flood_3ds():
    return chunk(0x4D4D, chunk(0x3D3D, b"".join(chunk(0x1111) for _ in range(three_ds.MAX_CHUNKS - 10))))


def long_names_dts():
    return build(version=22, names=dts.MAX_COUNT)


def many_details_dts():
    return build(version=24, details=250_000)


def many_prims_dts(count=150_000):
    return build(prims=[(0, 3, k % 256) for k in range(count)], indices=(0, 1, 2), materials=tuple("m%d" % i for i in range(256)))


def jpeg_ff_flood():
    return b"\xff\xd8" + b"\xff" * (images.MAX_FILE_BYTES - 4)


def jpeg_stuffing_flood():
    return b"\xff\xd8" + b"\xff\x00" * ((images.MAX_FILE_BYTES - 2) // 2)


def jpeg_tiny_segments():
    return b"\xff\xd8" + (b"\xff\xe0" + struct.pack(">H", 2)) * ((images.MAX_FILE_BYTES - 2) // 4)


def jpeg_long_noise():
    return b"\xff\xd8" + bytes(images.MAX_FILE_BYTES - 2)


def jpeg_late_frame_header():
    """A valid frame header placed behind more than the scanned bytes: refused, not found."""
    pad = b"\xff\xfe" + struct.pack(">H", 65535) + bytes(65533)
    return b"\xff\xd8" + pad * 20 + b"\xff\xc0" + struct.pack(">HBHH", 11, 8, 16, 16) + bytes(8)


WORST_SHAPES = {
    "groups.3ds": many_groups_3ds, "meshes.3ds": many_meshes_3ds, "deep.3ds": deep_nesting_3ds,
    "flood.3ds": chunk_flood_3ds, "names.dts": long_names_dts, "details.dts": many_details_dts,
    "prims.dts": many_prims_dts,
}
WORST_JPEGS = {"ff.jpg": jpeg_ff_flood, "stuff.jpg": jpeg_stuffing_flood, "seg.jpg": jpeg_tiny_segments,
               "noise.jpg": jpeg_long_noise, "late.jpg": jpeg_late_frame_header}


def _load(name, data, limit=None):
    began = time.perf_counter()
    result = (load_dts if name.endswith(".dts") else load_3ds)(data) if limit is None else \
        (load_dts if name.endswith(".dts") else load_3ds)(data, limit)
    return result, time.perf_counter() - began


# -- 1: parts and triangles per shape -----------------------------------------------------------

def test_one_part_per_material_across_meshes():
    two = file_3ds(material("A"), material("B"), mesh_object("one"), mesh_object("two", groups=(("B", range(12)),)))
    shape = parse_3ds(two)
    assert [p.material for p in shape.parts] == [0, 1]
    assert [len(p.indices) // 3 for p in shape.parts] == [6, 6 + 12] and shape.dropped_faces == 0
    for part in shape.parts:
        assert part.indices.max() < len(part.positions) and len(part.positions) == len(part.normals) == len(part.uvs)
        assert len(set(map(tuple, part.indices.reshape(-1, 3).tolist()))) > 1


def test_hostile_group_flood_is_bounded_in_parts_and_time():
    data = many_groups_3ds()
    assert len(data) < 400_000
    shape = parse_3ds(data, time_limit=30.0)
    assert len(shape.parts) <= three_ds.MAX_PARTS and shape.triangle_count == 60 * 256
    result, took = _load("groups.3ds", data)
    assert took < three_ds.DEFAULT_TIME_LIMIT_S + SLACK_S
    assert result is None or len(result.parts) <= three_ds.MAX_PARTS


def test_part_and_triangle_caps_refuse_the_shape(monkeypatch):
    monkeypatch.setattr(three_ds, "MAX_PARTS", 1)
    with pytest.raises(ThreeDSError):
        parse_3ds(cube_file())                                     # two materials in use
    monkeypatch.setattr(three_ds, "MAX_PARTS", 256)
    monkeypatch.setattr(three_ds, "MAX_SHAPE_TRIANGLES", 11)
    with pytest.raises(ThreeDSError):
        parse_3ds(cube_file())                                     # 12 triangles
    assert load_3ds(cube_file()) is None
    monkeypatch.setattr(three_ds, "MAX_SHAPE_TRIANGLES", 4)
    five = build(prims=[(0, 3, 0)] * 4 + [(3, 3, 0)], indices=(0, 1, 2, 1, 2, 3))
    with pytest.raises(DtsError):
        parse_dts(five)
    assert load_dts(five) is None
    monkeypatch.setattr(three_ds, "MAX_SHAPE_TRIANGLES", 5)
    assert load_dts(five) is not None


@pytest.mark.parametrize("name", sorted(WORST_SHAPES))
def test_worst_case_shapes_finish_within_the_parse_limit(name):
    data = WORST_SHAPES[name]()
    assert len(data) <= three_ds.MAX_FILE_BYTES
    result, took = _load(name, data)
    assert took < three_ds.DEFAULT_TIME_LIMIT_S + SLACK_S, (name, took)
    assert result is None or len(result.parts) <= three_ds.MAX_PARTS


# -- 3: JPEG header scan ------------------------------------------------------------------------

@pytest.mark.parametrize("name", sorted(WORST_JPEGS))
def test_jpeg_marker_floods_are_refused_quickly(name):
    data = WORST_JPEGS[name]()
    began = time.perf_counter()
    with pytest.raises(images.ImageError):
        images.header_size(data)
    assert time.perf_counter() - began < 0.05
    began = time.perf_counter()
    assert images.load_image(data) is None
    assert time.perf_counter() - began < 0.05


def test_jpeg_header_still_found_with_padding_and_app_segments():
    app = b"\xff\xe1" + struct.pack(">H", 502) + bytes(500)
    data = b"\xff\xd8" + b"\xff\xff" + app * 3 + b"\xff\xc2" + struct.pack(">HBHHB", 11, 8, 48, 64, 3) + bytes(20)
    assert images.header_size(data) == (64, 48, "jpeg")
    assert images.header_size(b"\xff\xd8\xff\xc0" + struct.pack(">HBHHB", 11, 8, 2, 3, 3)) == (3, 2, "jpeg")
    with pytest.raises(images.ImageError):
        images.header_size(b"\xff\xd8" + bytes(images.MAX_FILE_BYTES))        # the size cap comes first


# -- 4: node placement --------------------------------------------------------------------------

def test_absurd_translations_and_placements_are_refused():
    assert load_dts(build(translation=(1.0, 2.0, 3.0))) is not None
    with pytest.raises(DtsError):
        parse_dts(build(translation=(3.0e38, 0.0, 0.0)))               # finite, but absurd
    with pytest.raises(DtsError):
        parse_dts(build(chain=2, translation=(6.0e6, 0.0, 0.0)))       # each is fine, the chain sums past the cap
    big = tuple((x * 1.0e6, 0.0, 0.0) for x in range(1, 5))
    with pytest.raises(DtsError):
        parse_dts(build(verts=big, translation=(9.0e6, 0.0, 0.0)))     # vertices alone are fine; placed they are not
    assert load_dts(build(chain=2, translation=(3.0e6, 0.0, 0.0))) is not None
    shape = load_dts(build(chain=3, translation=(1.0e6, 0.0, 0.0)))
    assert np.isfinite(shape.bounds_min).all() and np.isfinite(shape.bounds_max).all()


# -- 5: lookups by kind -------------------------------------------------------------------------

def _found(store, kind, key):
    store.want(kind, key)
    return store.drain(10.0)


def test_image_lookups_only_resolve_image_files_in_a_fixed_order(tmp_path):
    pygame = pytest.importorskip("pygame")
    surf = pygame.Surface((4, 4))
    for name, rgb in (("pic.gif", (1, 1, 1)), ("pic.png", (200, 0, 0)), ("plain.png", (0, 0, 200))):
        surf.fill(rgb)
        pygame.image.save(surf, str(tmp_path / name))
    (tmp_path / "plain").write_bytes((tmp_path / "plain.png").read_bytes())
    (tmp_path / "plain.png").unlink()
    (tmp_path / "foo.txt").write_bytes(b"text")
    (tmp_path / "foo.3ds").write_bytes(cube_file())
    (tmp_path / "index.json").write_text("{}")
    (tmp_path / "bar.3ds").write_bytes(cube_file())
    store = AssetStore(tmp_path)
    try:
        (_, _, img), = _found(store, KIND_IMAGE, "pic")
        assert img is not None and tuple(img.rgba[:3]) == (200, 0, 0)            # .png before .gif
        (_, _, img), = _found(store, KIND_IMAGE, "plain")
        assert img is not None and tuple(img.rgba[:3]) == (0, 0, 200)            # an extensionless file counts last
        assert _found(store, KIND_IMAGE, "foo") == [] and _found(store, KIND_IMAGE, "index") == []
        assert store.images_failed == 0                                          # not resolved, so not marked failed
        assert _found(store, KIND_SHAPE, "bar") == [] and _found(store, KIND_SHAPE, "bar.png") == []
        assert _found(store, KIND_SHAPE, "index.json") == [] and _found(store, KIND_SHAPE, "foo.txt") == []
        (_, key, shape), = _found(store, KIND_SHAPE, "foo.3ds")
        assert shape is not None
    finally:
        store.close()


# -- 6: names and details loops observe the deadline --------------------------------------------

@pytest.mark.parametrize("make", [long_names_dts, many_details_dts])
def test_names_and_details_loops_stop_at_the_deadline(make):
    data = make()
    began = time.perf_counter()
    with pytest.raises(DtsError):
        parse_dts(data, time_limit=0.01)
    assert time.perf_counter() - began < 0.1


# -- 2: the worker thread -----------------------------------------------------------------------

_BLOB_DIR = {}


def _worst_case_blobs(directory):
    """The five worst-case files are written once per run (about 12 MB); every later queue of them is made
    of hard links to those files, so the worker parses the same bytes without a copy on disk each time."""
    base = _BLOB_DIR.get("dir")
    if base is None or not base.is_dir():
        base = directory.parent / "worst_case_blobs"
        base.mkdir(exist_ok=True)
        for i, blob in enumerate([many_groups_3ds(), long_names_dts(), many_details_dts(), many_prims_dts(),
                                  chunk_flood_3ds()]):
            (base / ("blob%d%s" % (i, ".3ds" if blob[:2] == b"MM" else ".dts"))).write_bytes(blob)
        _BLOB_DIR["dir"] = base
    return sorted(base.iterdir())


def _write_worst_case(directory, count):
    blobs = _worst_case_blobs(directory)
    names = []
    for i in range(count):
        src = blobs[i % len(blobs)]
        name = "w%03d%s" % (i, src.suffix)
        try:
            os.link(src, directory / name)
        except OSError:                                   # no hard links here: a symlink reads the same bytes
            os.symlink(src, directory / name)
        names.append(name)
    return names


def test_parsing_runs_off_the_calling_thread(tmp_path, monkeypatch):
    seen = []
    real = assets.load_3ds
    monkeypatch.setattr(assets, "load_3ds", lambda data: (seen.append(threading.current_thread()), real(data))[1])
    (tmp_path / "cube.3ds").write_bytes(cube_file())
    store = AssetStore(tmp_path)
    try:
        (_, _, shape), = _found(store, KIND_SHAPE, "cube.3ds")
        assert shape is not None and len(seen) == 1 and seen[0] is not threading.current_thread()
        assert seen[0].name == "pyreborn3d-assets"
    finally:
        store.close()


def test_a_queue_of_worst_case_files_never_stalls_the_calling_thread(tmp_path):
    names = _write_worst_case(tmp_path, 200)
    store = AssetStore(tmp_path)
    worst, worst_wall, frames, end = 0.0, 0.0, 0, time.monotonic() + 3.0
    try:
        while time.monotonic() < end:
            began, cpu_began = time.perf_counter(), time.thread_time()
            for name in names:                       # the renderer re-asks for every missing name each frame
                store.want(KIND_SHAPE, name)
            while store.take() is not None:
                pass
            worst = max(worst, time.thread_time() - cpu_began)     # CPU of this thread: not time lost to the GIL
            worst_wall = max(worst_wall, time.perf_counter() - began)
            frames += 1
            time.sleep(0.004)
        assert frames > 20 and store.pending > 0     # still working through the queue
        assert worst < 0.1, "frame-thread asset time reached %.3f s of CPU" % worst
        assert worst_wall < 1.0, "frame-thread asset time reached %.3f s wall" % worst_wall
        began = time.perf_counter()
    finally:
        store.close()
    assert time.perf_counter() - began < 2.0         # shutdown does not wait for the queue
    assert store._thread is not None and not store._thread.is_alive()


def test_a_queue_of_worst_case_files_keeps_frames_inside_their_budget_with_gl(tmp_path):
    from test_pyreborn3d_content import _egl_context
    from pyreborn3d.render.renderer import Renderer
    ctx = _egl_context()
    names = _write_worst_case(tmp_path, 200)
    for i in range(20):                              # and some honest files among them
        (tmp_path / ("ok%d.3ds" % i)).write_bytes(cube_file())
    store = AssetStore(tmp_path)
    renderer = Renderer(ctx, store)
    worst, worst_wall, end = 0.0, 0.0, time.monotonic() + 3.0
    try:
        while time.monotonic() < end:
            for name in names + ["ok%d.3ds" % i for i in range(20)]:
                renderer.gpu.shape(name)
            began, cpu_began = time.perf_counter(), time.thread_time()
            renderer.gpu.update()
            cpu = time.thread_time() - cpu_began          # the frame thread's own work, not time spent waiting
            worst = max(worst, cpu)                       # for the GIL while the worker parses
            worst_wall = max(worst_wall, time.perf_counter() - began)
            time.sleep(0.004)
        assert worst < 0.05, "frame-thread asset pump used %.3f s of CPU" % worst
        assert worst_wall < 1.0, "frame-thread asset pump took %.3f s wall" % worst_wall   # still bounded
        assert renderer.gpu.shapes                    # the honest files still got through
    finally:
        renderer.release()
    assert store._thread is not None and not store._thread.is_alive()


def test_parse_budget_leaves_later_shapes_unparsed(tmp_path):
    (tmp_path / "a.3ds").write_bytes(cube_file())
    (tmp_path / "b.3ds").write_bytes(cube_file())
    store = AssetStore(tmp_path)
    store.shape_budget_s = 0.0
    try:
        store.want(KIND_SHAPE, "a.3ds")
        store.want(KIND_SHAPE, "b.3ds")
        done = store.drain(10.0)
        assert [r for _k, _n, r in done] == [None, None]
        assert store.shapes_failed == 2 and store.shapes_skipped == 2 and store.shape_parse_s == 0.0
    finally:
        store.close()


def test_budget_is_spent_by_parsing(tmp_path):
    for i in range(3):
        (tmp_path / ("s%d.3ds" % i)).write_bytes(many_groups_3ds(meshes=8))
    store = AssetStore(tmp_path)
    store.shape_budget_s = 0.001                      # the first parse spends it
    try:
        for i in range(3):
            store.want(KIND_SHAPE, "s%d.3ds" % i)
            store.drain(10.0)
        assert store.shape_parse_s > 0.001 and store.shapes_skipped >= 2
    finally:
        store.close()


def test_results_nobody_asks_for_any_more_are_dropped(tmp_path, monkeypatch):
    (tmp_path / "a.3ds").write_bytes(cube_file())
    monkeypatch.setattr(assets, "WANT_TTL_S", 0.05)
    store = AssetStore(tmp_path)
    try:
        store.want(KIND_SHAPE, "a.3ds")
        deadline = time.monotonic() + 5.0
        while store.busy and time.monotonic() < deadline:
            time.sleep(0.002)                         # finished, waiting in the result queue
        time.sleep(0.12)                              # nobody asks again
        assert store.take() is None and store.shapes_loaded == 0 and store.shapes_failed == 0
        # a request that is never re-asked is dropped before it is read
        store.want(KIND_SHAPE, "gone.3ds")
        time.sleep(0.3)
        assert store.pending == 0
    finally:
        store.close()


def test_close_stops_the_worker_and_is_idempotent(tmp_path):
    names = _write_worst_case(tmp_path, 12)
    store = AssetStore(tmp_path)
    for name in names:
        store.want(KIND_SHAPE, name)
    time.sleep(0.05)
    began = time.perf_counter()
    store.close()
    store.close()
    assert time.perf_counter() - began < 2.0
    assert not store._thread.is_alive()
    store.want(KIND_SHAPE, "later.3ds")               # ignored after close
    assert store.pending == 0 and store.take() is None
    assert not any(t.name == "pyreborn3d-assets" and t.is_alive() for t in threading.enumerate())
