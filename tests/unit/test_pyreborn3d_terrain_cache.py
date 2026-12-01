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


# -- review fixes: stable stamps, and a bound on the disk used across servers --------------------------------------

import random  # noqa: E402

from reborn_protocol.link3d.terrain import inflate_chunk  # noqa: E402


def _stages(c):
    e1 = encode_chunk(c)
    c2 = decode_chunk(e1)
    e2 = encode_chunk(c2) if c2 is not None else None
    c3 = decode_chunk(e2) if e2 is not None else None
    return e1, e2, (encode_chunk(c3) if c3 is not None else None)


def unsettled_chunk(index, settles=True):
    """The ``index``-th chunk (random bytes that decode) whose re-encoding is not the bytes it came from: one that
    settles on the next round (``settles``), or one that does not settle within two rounds."""
    found = 0
    for seed in range(2000):
        rnd = random.Random(seed)
        c = decode_chunk(bytes(rnd.randrange(256) for _ in range(1 + 2 + 256 + 1 + 3000)))
        if c is None:
            continue
        e1, e2, e3 = _stages(c)
        if e2 is None or e1 == e2:
            continue
        if (e3 == e2) == settles:
            if found == index:
                return c
            found += 1
    pytest.skip("no such chunk found")


def test_the_stamp_reported_after_a_reload_is_the_one_computed_at_store_time(tmp_path):
    """The stamp at load was crc(re-encoding of the decoded file), at store crc(canonical of the chunk as received);
    for a chunk that is not stable under decode-and-encode they differed, so the server resent it every session."""
    cache = TerrainCache(tmp_path)
    stored = 0
    for seed in range(8):
        c = unsettled_chunk(seed)
        if cache.store(seed, 0, c):
            stored += 1
            at_store = cache.stamps[(seed, 0)]
            fresh = TerrainCache(tmp_path)
            fresh.load()
            assert fresh.stamps[(seed, 0)] == at_store, "stamp changed across a reload"
            assert fresh.discarded == 0
    assert stored == 8


def test_a_chunk_that_never_settles_is_not_cached_and_so_never_reports_a_wrong_stamp(tmp_path):
    cache = TerrainCache(tmp_path)
    assert not cache.store(0, 0, unsettled_chunk(0, settles=False))
    assert os.listdir(tmp_path) == [] and cache.request_stamps() == [0] * 256


def test_a_file_that_does_not_re_encode_to_its_own_bytes_is_discarded_at_load(tmp_path):
    c = unsettled_chunk(3, settles=True)
    (tmp_path / "heights0-0.dat").write_bytes(zlib.compress(encode_chunk(c)))        # written by an older version
    cache = TerrainCache(tmp_path)
    assert cache.load() == {} and cache.discarded == 1 and not (tmp_path / "heights0-0.dat").exists()


def test_stored_files_re_encode_to_exactly_their_bytes(tmp_path):
    cache = TerrainCache(tmp_path)
    for seed in range(5):
        cache.store(seed, 1, unsettled_chunk(seed))
    for name in os.listdir(tmp_path):
        plain = inflate_chunk((tmp_path / name).read_bytes())
        assert encode_chunk(decode_chunk(plain)) == plain


def _server_dir(root, name, files, age):
    d = root / name / "levels3d" / "heights"
    d.mkdir(parents=True)
    for i in range(files):
        f = d / ("heights%d-0.dat" % i)
        f.write_bytes(b"x" * 1000)
        os.utime(f, (age, age))
    (root / name / "other.bin").write_bytes(b"keep me")                  # not ours: never touched
    return d


def test_the_total_disk_use_across_servers_is_capped_oldest_server_first(tmp_path, monkeypatch):
    from pyreborn3d import terrain_cache as tcache
    monkeypatch.setattr(tcache, "TOTAL_CAP_BYTES", 5500)
    servers = tmp_path / "servers"
    oldest = _server_dir(servers, "a_1", 3, 1_000_000)
    middle = _server_dir(servers, "b_2", 3, 2_000_000)
    newest = _server_dir(servers, "c_3", 3, 3_000_000)
    mine = _server_dir(servers, "me_4", 2, 4_000_000)
    cache = TerrainCache(mine)
    cache.load()
    left = [d for d in (oldest, middle, newest, mine) if d.exists() and any(d.iterdir())]
    # (mine's two fake files are not valid chunks: the load that follows the eviction discards them)
    assert oldest not in left and middle not in left and newest in left     # 11000 -> 8000 -> 5000 <= 5500
    assert mine.exists()
    assert (servers / "a_1" / "other.bin").read_bytes() == b"keep me"
    assert cache.evicted_servers == 2


def test_the_cap_never_evicts_the_server_in_use(tmp_path, monkeypatch):
    from pyreborn3d import terrain_cache as tcache
    monkeypatch.setattr(tcache, "TOTAL_CAP_BYTES", 10)
    servers = tmp_path / "servers"
    mine = _server_dir(servers, "me_4", 3, 1)                            # the oldest, and the one in use
    _server_dir(servers, "other_5", 3, 9_000_000)
    cache = TerrainCache(mine)
    cache.load()
    assert cache.evicted_servers == 1 and not (servers / "other_5" / "levels3d" / "heights").exists()
    assert mine.exists()                                                 # its own files were judged by the load alone
