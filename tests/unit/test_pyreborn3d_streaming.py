"""Files arriving while the scene streams in: the asset store picks a file up the moment the session has it, and
the offscreen run can wait for assets by itself."""
from __future__ import annotations

import time
from types import SimpleNamespace

import pytest

np = pytest.importorskip("numpy")
pytest.importorskip("reborn_protocol.link3d")

from pyreborn3d import Session3D  # noqa: E402
from pyreborn3d.content import assets as assets_mod  # noqa: E402
from pyreborn3d.content.assets import KIND_IMAGE, KIND_SHAPE, AssetStore  # noqa: E402

from .test_pyreborn3d import FakeClient, Ticker  # noqa: E402
from .test_pyreborn3d_content import file_3ds, material, mesh_object  # noqa: E402


def _tiny_shape():
    return file_3ds(material("m", ""), mesh_object(groups=[("m", [0])]))


def _wait_for(store, timeout):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        got = store.take()
        if got is not None:
            return got
        time.sleep(0.005)
    return None


def test_a_file_that_arrives_after_the_first_look_is_loaded_at_once_not_after_the_retry_pause(tmp_path):
    assert assets_mod.RETRY_MISSING_S >= 1.0       # the pause the arrival hook exists to skip
    store = AssetStore(tmp_path)
    try:
        store.want(KIND_SHAPE, "late.3ds")
        time.sleep(0.15)                            # the worker looked, found nothing, and is waiting out the pause
        (tmp_path / "late.3ds").write_bytes(_tiny_shape())
        store.file_arrived("late.3ds")
        got = _wait_for(store, 0.6)
        assert got is not None and got[0] == KIND_SHAPE and got[1] == "late.3ds" and got[2] is not None
    finally:
        store.close()


def test_an_arriving_image_is_found_by_its_stem(tmp_path):
    store = AssetStore(tmp_path)
    try:
        store.want(KIND_IMAGE, "wood")
        time.sleep(0.15)
        import zlib
        import struct

        def png():
            def ck(tag, data):
                return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data))
            raw = b"\x00" + b"\xff\x00\x00\xff"
            return (b"\x89PNG\r\n\x1a\n" + ck(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 6, 0, 0, 0))
                    + ck(b"IDAT", zlib.compress(raw)) + ck(b"IEND", b""))
        (tmp_path / "wood.png").write_bytes(png())
        store.file_arrived("Wood.PNG")
        got = _wait_for(store, 0.6)
        assert got is not None and got[:2] == (KIND_IMAGE, "wood") and got[2] is not None
    finally:
        store.close()


def test_an_arrival_of_an_unrelated_name_does_not_spin_the_worker(tmp_path):
    store = AssetStore(tmp_path)
    try:
        store.want(KIND_SHAPE, "never.3ds")
        time.sleep(0.15)
        store.file_arrived("other.3ds")
        assert _wait_for(store, 0.3) is None
        assert store.shapes_failed == 0
    finally:
        store.close()


# -- the session reports what the TCP side stored -------------------------------------------------------------------

class ListeningClient(FakeClient):
    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self.slots = {}

    def add_listener(self, name, fn):
        self.slots.setdefault(name, []).append(fn)
        return lambda: None


def test_session_forwards_stored_files_to_its_listener():
    s = Session3D("127.0.0.1", 1, clock=Ticker(), client_factory=lambda h, p, version: ListeningClient(h, p, version))
    assert s._tcp_login()
    seen = []
    s.file_listener = seen.append
    for fn in s.client.slots["on_file"]:
        fn("wood.png", b"x")
    assert seen == ["wood.png"]
    s.file_listener = None
    for fn in s.client.slots["on_file"]:
        fn("wood.png", b"x")                         # nobody listening: nothing happens
    assert seen == ["wood.png"]


def test_a_client_without_listeners_still_logs_in():
    s = Session3D("127.0.0.1", 1, clock=Ticker(), client_factory=lambda h, p, version: FakeClient(h, p, version))
    assert s._tcp_login()


# -- unresolved assets, for the screenshot wait ---------------------------------------------------------------------

def _gpu(shapes=(), failed=(), textures=(), failed_textures=(), refused=(), parts=None):
    shape_objs = {k: SimpleNamespace(parts=[SimpleNamespace(texture=t) for t in (parts or {}).get(k, ())]) for k in shapes}
    return SimpleNamespace(shapes=shape_objs, textures={k: object() for k in textures}, _failed_shapes=set(failed),
                           _failed_textures=set(failed_textures), refused_textures=set(refused), store=object())


def _world(*shape_names, materials=()):
    objs = {i: SimpleNamespace(class_name="GameObject", shape=n) for i, n in enumerate(shape_names)}
    return SimpleNamespace(objects=objs, materials=list(materials))


def test_unresolved_counts_shapes_and_textures_not_yet_loaded_or_failed():
    from pyreborn3d.render.gpu_assets import unresolved_assets
    world = _world("a.3ds", "A.3DS", "b.3ds", "c.dif", "", materials=["Grass.png"])
    gpu = _gpu(shapes=["a.3ds"], failed=["b.3ds"], parts={"a.3ds": ["wood", "roof"]}, textures=["wood"])
    # a.3ds loaded, b.3ds failed, c.dif is not a shape the renderer reads; roof and grass textures are pending
    assert unresolved_assets(world, gpu) == 2
    gpu.refused_textures.add("roof")
    gpu.textures["grass"] = object()
    assert unresolved_assets(world, gpu) == 0


def test_unresolved_is_zero_without_a_store():
    from pyreborn3d.render.gpu_assets import unresolved_assets
    gpu = _gpu()
    gpu.store = None
    assert unresolved_assets(_world("a.3ds"), gpu) == 0


def test_settle_watch_needs_quiet_for_the_whole_window():
    from pyreborn3d.app import SettleWatch
    w = SettleWatch(quiet=1.0)
    assert not w.update(0.0, ghosts=10, pending=0)           # a first look is never settled
    assert not w.update(0.5, ghosts=10, pending=0)
    assert w.update(1.1, ghosts=10, pending=0)
    assert not w.update(1.2, ghosts=11, pending=0)           # a new ghost restarts the window
    assert not w.update(2.0, ghosts=11, pending=3)           # pending work does too
    assert not w.update(2.1, ghosts=11, pending=0)
    assert w.update(3.2, ghosts=11, pending=0)


def test_a_flood_of_arrival_names_keeps_the_store_bounded_and_the_worker_quiet(tmp_path):
    store = AssetStore(tmp_path)
    try:
        store.want(KIND_SHAPE, "never.3ds")
        time.sleep(0.15)
        for n in range(20000):
            store.file_arrived("flood%d.png" % n + "x" * 100)
        assert len(store._arrivals) <= assets_mod.MAX_ARRIVALS
        assert len(store._missing_until) <= assets_mod.MAX_QUEUE and len(store._requests) <= assets_mod.MAX_QUEUE
        listings = []
        real = store._relist
        store._relist = lambda now: (listings.append(now), real(now))[1]
        for _ in range(50):
            store.file_arrived("unrelated.png")      # nobody asked for it: no listing, no look
        time.sleep(0.3)
        assert listings == [] or len(listings) <= 2
        assert store.shapes_failed == 0
    finally:
        store.close()
