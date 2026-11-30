"""The terrain chunk cache: round trip, stamps, and hostile files."""
import os
import stat
import zlib

import pytest

from pyreborn3d.session import Session3D
from pyreborn3d.terrain_cache import MAX_FILE_BYTES, TerrainCache, stamp_of
from reborn_protocol.link3d.terrain import TerrainChunk, chunk_stamp, decode_chunk, encode_chunk, pack_chunk


def chunk(seed=0, blend=False):
    c = TerrainChunk()
    c.heights = [seed * 7 + (i % 16) * 3 + (i // 16) * 2 for i in range(256)]
    c.materials = [i % 3 for i in range(256)]
    if blend:
        c.secondary = [1] * 256
        c.blend = [5] * 256
        c = decode_chunk(encode_chunk(c))       # what a client holds after a chunk event: the larger alpha is primary
    return c


def test_round_trip_keeps_heights_and_reports_the_canonical_stamp(tmp_path):
    cache = TerrainCache(tmp_path / "heights")
    a, b = chunk(1), chunk(2, blend=True)
    assert cache.store(3, 5, a) and cache.store(15, 0, b)
    fresh = TerrainCache(tmp_path / "heights")
    got = fresh.load()
    assert set(got) == {(3, 5), (15, 0)} and got[(3, 5)].heights == a.heights
    stamps = fresh.request_stamps()
    assert len(stamps) == 256 and stamps[5 * 16 + 3] == stamp_of(a) == chunk_stamp(encode_chunk(a))
    assert stamps[0 * 16 + 15] == stamp_of(b) and sum(1 for s in stamps if s) == 2
    assert fresh.discarded == 0


def test_a_rewrite_with_the_same_stamp_touches_nothing(tmp_path):
    cache = TerrainCache(tmp_path)
    assert cache.store(0, 0, chunk(1))
    path = tmp_path / "heights0-0.dat"
    before = path.stat().st_mtime_ns
    assert not cache.store(0, 0, chunk(1)) and path.stat().st_mtime_ns == before
    assert cache.store(0, 0, chunk(9)) and cache.written == 2


def test_files_are_private_and_no_temp_file_is_left(tmp_path):
    TerrainCache(tmp_path).store(2, 2, chunk())
    assert stat.S_IMODE((tmp_path / "heights2-2.dat").stat().st_mode) == 0o600
    assert sorted(os.listdir(tmp_path)) == ["heights2-2.dat"]


def test_a_cache_with_no_root_does_nothing():
    cache = TerrainCache(None)
    assert cache.load() == {} and not cache.store(0, 0, chunk()) and cache.request_stamps() == [0] * 256


@pytest.mark.parametrize("name, data", [
    ("heights1-1.dat", b"not zlib at all"),
    ("heights1-1.dat", zlib.compress(b"\x02" + b"\x00" * 5)),                  # inflates, too short to decode
    ("heights1-1.dat", b"\x00" * (MAX_FILE_BYTES + 1)),                        # oversized
    ("heights1-1.dat", b""),
    ("heights1-1.dat", zlib.compress(b"\x00" * (4 * 1024 * 1024))),            # zlib bomb: inflates past the cap
])
def test_a_corrupt_or_oversized_file_is_discarded_not_loaded(tmp_path, name, data):
    (tmp_path / name).write_bytes(data)
    cache = TerrainCache(tmp_path)
    assert cache.load() == {} and cache.discarded == 1 and cache.request_stamps() == [0] * 256
    assert not (tmp_path / name).exists()            # and it is not read again next time


def test_names_that_are_not_ours_or_out_of_range_are_ignored_and_kept(tmp_path):
    good = pack_chunk(chunk())
    for name in ("heights16-0.dat", "heights01-0.dat", "heights0-0.dat.bak", "notes.txt", "heights-1-0.dat"):
        (tmp_path / name).write_bytes(good)
    cache = TerrainCache(tmp_path)
    assert cache.load() == {} and cache.discarded == 0
    assert len(os.listdir(tmp_path)) == 5


def test_a_symlink_is_refused(tmp_path):
    target = tmp_path / "elsewhere.bin"
    target.write_bytes(pack_chunk(chunk()))
    (tmp_path / "heights0-0.dat").symlink_to(target)
    cache = TerrainCache(tmp_path)
    assert cache.load() == {} and cache.discarded == 1
    assert target.exists()                           # only the link is removed


def test_cached_chunks_enter_the_world_with_the_block_and_never_over_a_server_chunk(tmp_path):
    cache = TerrainCache(tmp_path)
    cache.store(0, 0, chunk(1))
    cache.store(1, 0, chunk(2))
    s = Session3D("h", 1, terrain_cache_dir=tmp_path)
    s._cached_chunks = s.terrain_cache.load()
    s._apply_terrain_cache()
    assert s.world.terrain.chunk_count == 0 and s._cached_chunks         # no TerrainBlock yet: wait
    s.world.terrain.present = True
    s.world.terrain.set_chunk(0, 0, chunk(77))                           # the server already sent this one
    s._apply_terrain_cache()
    assert s.terrain_from_cache == 1 and s.world.terrain.chunks[(0, 0)].heights == chunk(77).heights
    assert s.world.terrain.chunks[(1, 0)].heights == chunk(2).heights and not s._cached_chunks
