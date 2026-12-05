"""Replicator cover in the 3D client: the world model feeding the library's cover set, texture gating, the
per-cell slot stores, hostile ghosts, and (with an EGL context) the GL upload.

The pure half needs no graphics library; the renderer tests skip before importing the renderer or the grass module
(no numpy, moderngl or pygame there).
"""
import math
from types import SimpleNamespace

import pytest

pytest.importorskip("reborn_protocol.link3d")

from reborn_protocol.link3d import GhostCreated, GhostDeleted, GhostUpdated  # noqa: E402
from reborn_protocol.link3d.objects import ReplicatorState  # noqa: E402
from reborn_protocol.link3d.terrain import TerrainChunk  # noqa: E402

from pyreborn3d import Session3D, World  # noqa: E402
from pyreborn3d import cover as cover_mod  # noqa: E402
from pyreborn3d.controls import sample_terrain  # noqa: E402
from pyreborn3d.cover import (CELL, CHUNK, INVALIDATE_MAX_WAIT_S, INVALIDATE_QUIET_S, MAX_COVER_TEXTURES,  # noqa: E402
                              MAX_JITTER, MAX_NAMES, MAX_REPLICATORS, ROW, Cover, SlotStore, jitter_piece, terrain_ground)

from .test_pyreborn3d import FakeClient, Ticker  # noqa: E402

GRASS = "DynamicGrassReplicator"
SHAPES = "DynamicShapeReplicator"


def grass_state(**kw):
    st = ReplicatorState(init=True, seed=7, shape_files="tuft.png", radius=2, min_objects=9, max_objects=9,
                         box_min=(-256, -256, -100), box_max=(256, 256, 100), scale_min=(1.0, 1.0, 1.0),
                         scale_max=(1.5, 1.5, 1.5), allow_terrain=True, allowed_slope=90)
    for k, v in kw.items():
        setattr(st, k, v)
    return st


def flat_terrain(height_units=0, square_size=8, holes=(), chunks=((0, 0), (1, 0), (0, 1), (1, 1))):
    t = World().terrain
    t.square_size = square_size
    for cx, cy in chunks:
        c = TerrainChunk()
        c.heights = [int(height_units)] * 256
        for x, y in holes:
            c.holes[y * 16 + x] = 1
        t.set_chunk(cx, cy, c)
    return t


def settle(cover, terrain, control, loaded=lambda n: True, steps=40, t0=0.0, shape_loaded=None):
    now = t0
    for _ in range(steps):
        cover.step(control, terrain, loaded, now, shape_loaded=shape_loaded)
        now += 1.0
    return now


def standing_terrain():
    """A terrain whose chunks cover world x, y in [-128, 128) at square size 1 around (0, 0)."""
    t = World().terrain
    t.square_size = 1
    for cy in range(16):
        for cx in range(16):
            c = TerrainChunk()
            c.heights = [8] * 256       # 1 m
            t.set_chunk(cx, cy, c)
    return t


# -- the world model feeds the cover ------------------------------------------------------------------

def test_replicator_ghosts_are_created_updated_and_deleted_in_the_cover():
    w = World()
    w.apply(GhostCreated(5, 4, GRASS, grass_state()))
    assert w.cover.replicators == 1 and w.cover.slot_names == ["tuft.png"]
    w.apply(GhostUpdated(5, 4, GRASS, grass_state(shape_files="other.png")))
    assert w.cover.replicators == 1 and w.cover.slot_names == ["other.png"]
    w.apply(GhostDeleted(5))
    assert w.cover.replicators == 0 and w.cover.slot_names == []


def test_a_ghost_index_that_becomes_another_class_leaves_the_cover():
    w = World()
    w.apply(GhostCreated(5, 4, GRASS, grass_state()))
    w.apply(GhostCreated(5, 4, "Sun", None))
    assert w.cover.replicators == 0


def test_shape_replicators_place_copies_beside_the_grass():
    w = World()
    w.apply(GhostCreated(1, 4, SHAPES, grass_state(shape_files="bush.3ds")))
    w.apply(GhostCreated(2, 4, GRASS, grass_state()))
    assert w.cover.replicators == 2 and w.cover.shape_replicators == 1
    assert w.cover.slot_names == ["tuft.png"]        # the shape file is not a texture request
    t = standing_terrain()
    settle(w.cover, t, (30.0, 30.0, 1.0))
    assert w.cover.drawn > 0 and w.cover.shape_copies > 0                   # grass rows and shape copies both held
    assert w.cover.instances == w.cover.drawn + w.cover.shape_copies        # the placers hold exactly what is drawn
    assert "1 shape ghosts (%d copies)" % w.cover.shape_copies in w.cover.hud_line()


# -- texture gating ------------------------------------------------------------------------------------

def test_a_ghost_whose_texture_is_not_loaded_is_not_stepped_and_appears_when_it_loads():
    c, t, have = Cover(), standing_terrain(), set()
    c.update(1, GRASS, grass_state())
    settle(c, t, (30.0, 30.0, 1.0), loaded=have.__contains__)
    assert c.instances == 0 and c.drawn == 0 and c.last_work == 0
    have.add("tuft.png")
    settle(c, t, (30.0, 30.0, 1.0), loaded=have.__contains__, t0=100.0)
    assert c.instances > 0 and c.drawn == c.instances
    have.clear()                                     # evicted again: nothing is held or drawn
    settle(c, t, (30.0, 30.0, 1.0), loaded=have.__contains__, t0=200.0)
    assert c.instances == 0 and c.drawn == 0


def test_a_texture_that_never_loads_draws_nothing_however_long_it_runs():
    c, t = Cover(), standing_terrain()
    c.update(1, GRASS, grass_state())
    settle(c, t, (30.0, 30.0, 1.0), loaded=lambda n: False, steps=300)
    assert c.drawn == 0 and c.cells_applied == 0 and c.instances == 0


# -- placement against the terrain ---------------------------------------------------------------------

def test_pieces_stand_on_the_ground_and_rows_have_the_documented_layout():
    c, t = Cover(), standing_terrain()
    c.update(1, GRASS, grass_state(radius=3))
    settle(c, t, (30.0, 30.0, 1.0))
    rows = c.rows(0)
    assert len(rows) == c.instances > 0 and all(len(r) == ROW for r in rows)
    for x, y, z, sx, sy, yaw, fade_end in rows:
        assert z == pytest.approx(1.02, abs=1e-4)      # ground 1 m plus the library's lift
        assert 1.0 <= sx <= 1.5 + 1e-6 and 0.0 <= yaw <= 2 * math.pi
        assert fade_end == pytest.approx(3 * 8 + 4)


def test_terrain_ground_matches_the_walkers_height_and_is_none_in_holes_and_off_the_grid():
    t = flat_terrain(height_units=16, square_size=2, holes=[(3, 3)])
    g = terrain_ground(t)
    for x, y in ((-255.5, -255.5), (-240.3, -250.7), (-230.0, -229.9)):
        z, nz = g(x, y)
        assert z == pytest.approx(sample_terrain(t, x, y).height) and nz == pytest.approx(1.0)
    assert g(-256 + 3 * 2 + 0.5, -256 + 3 * 2 + 0.5) is None       # the hole
    assert g(300.0, 0.0) is None and g(float("nan"), 0.0) is None   # off the grid
    assert terrain_ground(World().terrain)(0.0, 0.0) is None        # no terrain at all
    far = flat_terrain(chunks=[(0, 0)], square_size=2)
    assert terrain_ground(far)(100.0, 100.0) is None                # chunk not arrived


def test_ground_normal_follows_a_slope():
    t = World().terrain
    t.square_size = 1
    c = TerrainChunk()
    c.heights = [(i % 16) * 8 for i in range(256)]                 # 1 m up per square along x
    t.set_chunk(0, 0, c)
    z, nz = terrain_ground(t)(-120.5, -120.5)
    assert nz == pytest.approx(1 / math.sqrt(2), abs=1e-6)


# -- per-cell application, terrain restarts -----------------------------------------------------------

def test_cells_are_applied_only_when_the_placers_changed():
    c, t = Cover(), standing_terrain()
    c.update(1, GRASS, grass_state(radius=4))
    settle(c, t, (30.0, 30.0, 1.0), steps=60)
    settled, applied = c.revision, c.cells_applied
    assert settled > 0 and applied > 0 and c.drawn == c.instances
    settle(c, t, (30.0, 30.0, 1.0), t0=1000.0, steps=60)
    assert c.revision == settled and c.cells_applied == applied      # nothing changed: nothing applied


def test_walking_applies_a_few_cells_a_step_not_the_whole_cover():
    c, t = Cover(), standing_terrain()
    c.update(1, GRASS, grass_state(radius=6, min_objects=20, max_objects=20))
    now = settle(c, t, (30.0, 30.0, 1.0), steps=200)
    held, applied = c.drawn, c.cells_applied
    worst = 0
    for i in range(60):
        before = c.cells_applied
        c.step((30.0 + i * 0.5, 30.0, 1.0), t, lambda n: True, now)
        now += 1.0 / 60
        worst = max(worst, c.cells_applied - before)
    assert c.cells_applied > applied and worst < 20 and c.drawn >= held * 0.8


def _terrain_changes(c, t, control, now, seconds, every):
    """Step for ``seconds`` seconds, changing a chunk every ``every`` seconds; returns the restarts."""
    t0 = c.restarts
    n = 0
    while n * 0.05 < seconds:
        if every and n % max(1, int(every / 0.05)) == 0:
            chunk = TerrainChunk()
            chunk.heights = [(8 + n) % 100] * 256
            t.set_chunk(0, 0, chunk)
        c.step(control, t, lambda name: True, now + n * 0.05)
        n += 1
    return c.restarts - t0


def test_new_terrain_restarts_the_cover_once_the_chunks_have_been_quiet():
    c, t = Cover(), standing_terrain()
    c.update(1, GRASS, grass_state())
    now = settle(c, t, (30.0, 30.0, 1.0))
    assert c.drawn > 0
    restarts = c.restarts
    chunk = TerrainChunk()
    chunk.heights = [9] * 256
    t.set_chunk(0, 0, chunk)
    c.step((30.0, 30.0, 1.0), t, lambda n: True, now)
    assert c.restarts == restarts                                  # not at once
    c.step((30.0, 30.0, 1.0), t, lambda n: True, now + INVALIDATE_QUIET_S - 0.05)
    assert c.restarts == restarts
    c.step((30.0, 30.0, 1.0), t, lambda n: True, now + INVALIDATE_QUIET_S + 0.05)
    assert c.restarts == restarts + 1


def test_a_steady_stream_of_changing_chunks_restarts_at_most_once_per_max_wait():
    c, t = Cover(), standing_terrain()
    c.update(1, GRASS, grass_state())
    now = settle(c, t, (30.0, 30.0, 1.0))
    seconds = 6.0
    restarts = _terrain_changes(c, t, (30.0, 30.0, 1.0), now, seconds, every=0.1)    # never quiet for 0.25 s
    assert 1 <= restarts <= seconds / INVALIDATE_MAX_WAIT_S + 1
    assert _terrain_changes(c, t, (30.0, 30.0, 1.0), now + 100.0, 3.0, every=0) <= 1   # then quiet: at most the pending one


def test_a_chunk_identical_to_the_held_one_never_restarts_the_cover():
    c, t = Cover(), standing_terrain()
    c.update(1, GRASS, grass_state())
    now = settle(c, t, (30.0, 30.0, 1.0))
    restarts, rev = c.restarts, t.revision
    for i in range(100):
        same = TerrainChunk()
        same.heights = [8] * 256
        t.set_chunk(3, 3, same)                                    # the server resends what we hold
        c.step((30.0, 30.0, 1.0), t, lambda n: True, now + i * 0.5)
    assert t.revision == rev and c.restarts == restarts


def test_the_terrain_revision_follows_everything_the_ground_reads():
    t = World().terrain
    rev = t.revision
    t.square_size = 8
    assert t.revision == rev + 1
    t.square_size = 8
    assert t.revision == rev + 1                                   # same size: no change
    t.square_size = 4
    assert t.revision == rev + 2
    for attr in ("origin",):
        assert attr not in vars(t)                                 # derived from the square size, nothing stored
    chunk = TerrainChunk()
    t.set_chunk(0, 0, chunk)
    t.set_chunk(0, 0, TerrainChunk())
    assert t.revision == rev + 3                                   # an identical chunk is not a change
    changed = TerrainChunk()
    changed.holes[5] = 1
    t.set_chunk(0, 0, changed)
    assert t.revision == rev + 4


def test_chunks_that_arrive_before_the_square_size_do_not_leave_the_cover_empty():
    """The TerrainBlock ghost (square size) can arrive after the chunks: every cell placed meanwhile was empty."""
    c = Cover()
    t = World().terrain
    for cy in range(16):
        for cx in range(16):
            chunk = TerrainChunk()
            chunk.heights = [8] * 256
            t.set_chunk(cx, cy, chunk)
    c.update(1, GRASS, grass_state())
    now = settle(c, t, (30.0, 30.0, 1.0), steps=20)
    assert c.drawn == 0
    t.square_size = 8
    settle(c, t, (30.0, 30.0, 1.0), steps=60, t0=now)
    assert c.drawn > 0
    before = c.drawn
    t.square_size = 4                                              # a later size change moves the ground too
    settle(c, t, (30.0, 30.0, 1.0), steps=60, t0=now + 100.0)
    assert c.restarts >= 2 and c.drawn > 0 and before > 0


def test_a_changed_placement_field_restarts_the_cells():
    c, t = Cover(), standing_terrain()
    c.update(1, GRASS, grass_state(seed=1))
    settle(c, t, (30.0, 30.0, 1.0))
    a = sorted(c.rows(0))
    c.update(1, GRASS, grass_state(seed=2))
    settle(c, t, (30.0, 30.0, 1.0), t0=500.0)
    assert sorted(c.rows(0)) != a and c.drawn > 0


# -- hostile ghosts ------------------------------------------------------------------------------------

def test_too_many_replicators_are_refused_and_counted():
    c = Cover()
    for i in range(MAX_REPLICATORS + 40):
        c.update(i, GRASS, grass_state())
    assert c.replicators == MAX_REPLICATORS and c.rejected == 40
    assert c.update(0, GRASS, grass_state(seed=9))   # an existing ghost still updates at the cap
    c.remove(0)
    assert c.update(999, GRASS, grass_state())        # and a removal makes room


def test_distinct_textures_are_capped_and_unusable_names_are_dropped():
    names = ["../x.png", "a/b.png", "c:\\d.png", "..", "tex\x01.png", "x" * 300 + ".png", ".png"] + [
        "t%d.png" % i for i in range(40)]
    c = Cover()
    c.update(1, GRASS, grass_state(shape_files=",".join(names)))
    # clean_text drops the control character, so "tex\x01.png" arrives as the usable "tex.png"; the rest of the
    # first eight are refused and the 33 after them are never read
    assert c.slot_names == ["tex.png", "t0.png"]
    assert all("/" not in n and ".." not in n and "\x01" not in n for n in c.slot_names)
    many = Cover()
    for i in range(30):
        many.update(i, GRASS, grass_state(shape_files="u%d.png,v%d.png" % (i, i)))
    assert len(many.slot_names) == MAX_COVER_TEXTURES
    only_bad = Cover()
    only_bad.update(1, GRASS, grass_state(shape_files="../a.png,b/c.png"))
    assert only_bad.slot_names == []
    settle(only_bad, standing_terrain(), (30.0, 30.0, 1.0))
    assert only_bad.drawn == 0


def test_only_the_first_names_of_a_huge_list_are_read():
    c = Cover()
    c.update(1, GRASS, grass_state(shape_files=",".join("n%d.png" % i for i in range(5000))))
    assert len(c.slot_names) <= MAX_NAMES


def test_absurd_scales_and_non_finite_values_cannot_blow_up_the_rows():
    c, t = Cover(), standing_terrain()
    c.update(1, GRASS, grass_state(scale_min=(1e6, float("nan"), 1.0), scale_max=(1e6, float("inf"), 1.0),
                                   rotate_min=(float("nan"),) * 3, offset_z=float("inf"), radius=127))
    settle(c, t, (30.0, 30.0, 1.0))
    rows = c.rows(0)
    assert rows
    for row in rows:
        assert all(math.isfinite(v) for v in row)
        assert row[3] <= cover_mod.MAX_PIECE_SCALE and row[4] <= cover_mod.MAX_PIECE_SCALE


def test_instances_never_pass_the_library_total():
    c, t = Cover(max_instances=300), standing_terrain()
    c.update(1, GRASS, grass_state(radius=20, min_objects=100, max_objects=100))
    settle(c, t, (30.0, 30.0, 1.0), steps=200)
    assert c.instances <= 300


def test_one_step_does_bounded_work_whatever_the_ghost_asks():
    c, t = Cover(), standing_terrain()
    c.update(1, GRASS, grass_state(radius=64, min_objects=100, max_objects=100))
    work = c.step((30.0, 30.0, 1.0), t, lambda n: True, 0.0)
    assert 0 < work <= 400


# -- the step budget and the origin cell -------------------------------------------------------------

def _block_missing_share(c, x, y, radius=4):
    """The share of the cells of the control object's block that no live ghost holds (every ghost's box is the whole terrain)."""
    cx, cy = math.floor(x / CELL + 0.5), math.floor(y / CELL + 0.5)
    miss = tot = 0
    for key in c._live:
        have = c._set.cells(key)
        for dx in range(-radius, radius + 1):
            for dy in range(-radius, radius + 1):
                tot += 1
                miss += (cx + dx, cy + dy) not in have
    return miss / tot


def test_a_walking_player_keeps_the_cover_filled_ahead_at_12_m_per_s():
    """With the steady budget alone the placers fell behind for good (mean 15 % of the block missing at 12 m/s, 47 % at
    20 m/s); a step that ran out of budget now keeps the full budget for the next."""
    c, t = Cover(), standing_terrain()
    for i in range(16):
        c.update(i + 1, GRASS, grass_state(seed=i, radius=4, min_objects=9, max_objects=12, shape_files="a.png,b.png,c.png"))
    x, now = -100.0, 0.0
    now = settle(c, t, (x, 0.0, 1.0), steps=600, t0=now)
    shares = []
    for _ in range(300):                                           # 5 s at 12 m/s
        x += 12.0 / 60
        c.step((x, 0.0, 1.0), t, lambda n: True, now)
        now += 1.0 / 60
        shares.append(_block_missing_share(c, x, 0.0))
    assert sum(shares) / len(shares) < 0.06 and max(shares) < 0.2


def test_the_budget_drops_to_the_steady_one_only_after_a_step_that_finished():
    c, t = Cover(), standing_terrain()
    c.update(1, GRASS, grass_state(radius=4, min_objects=9, max_objects=12))
    c.step((30.0, 30.0, 1.0), t, lambda n: True, 0.0)
    assert c._filling                                              # the first step cannot finish the block
    settle(c, t, (30.0, 30.0, 1.0), steps=60)
    assert not c._filling and c.last_work <= cover_mod.STEADY_BUDGET
    c.step((60.0, 30.0, 1.0), t, lambda n: True, 100.0)            # a jump: this step runs out of budget ...
    assert c._filling                                              # ... so the next one gets the full budget


def test_natural_layout_grows_cover_in_the_origin_cell_and_reference_layout_keeps_the_dead_spot():
    for natural, grows in ((True, True), (False, False)):
        c, t = Cover(), standing_terrain()
        c.natural_layout = natural
        c.update(1, GRASS, grass_state(radius=3))
        settle(c, t, (-0.5, -0.5, 1.0), steps=80)
        assert (c.drawn > 0) is grows, natural
    c, t = Cover(), standing_terrain()
    c.update(1, GRASS, grass_state(radius=3))
    settle(c, t, (-0.5, -0.5, 1.0), steps=80)
    assert c.drawn > 0
    c.natural_layout = False                                       # switching later rebuilds the set: the dead spot applies
    settle(c, t, (-0.5, -0.5, 1.0), steps=80, t0=500.0)
    assert c.drawn == 0
    c.natural_layout = True
    settle(c, t, (-0.5, -0.5, 1.0), steps=80, t0=1000.0)
    assert c.drawn > 0


# -- natural layout (the draw-time jitter) --------------------------------------------------------------

def _library_rows(state, terrain, control=(30.0, 30.0, 1.0)):
    """The rows the library's own placement gives, in cell order, from a cover set apart from :class:`Cover`."""
    from reborn_protocol.link3d.replicate import CoverSet
    cs = CoverSet()
    cs.update(1, GRASS, state)
    g = terrain_ground(terrain)
    for _ in range(80):
        cs.step(control, g)
    return {cell: items for cell, items in cs.cells(1).items()}


def _covers(radius=3, n=49):
    state = grass_state(radius=radius, min_objects=n, max_objects=n, scale_min=(1.0, 1.0, 1.0), scale_max=(1.0, 1.0, 1.0))
    t = standing_terrain()
    out = {}
    for natural in (False, True):
        c = Cover()
        c.natural_layout = natural
        c.update(1, GRASS, state)
        settle(c, t, (30.0, 30.0, 1.0), steps=80)
        out[natural] = c
    return state, t, out


def test_reference_layout_gives_the_librarys_positions_bit_for_bit():
    state, t, covers = _covers()
    from array import array
    lib = sorted(tuple(array("f", (g.x, g.y, g.z))) for items in _library_rows(state, t).values() for g in items)   # rows are float32
    assert lib and sorted(r[:3] for r in covers[False].rows(0)) == lib


def test_natural_layout_is_deterministic_and_stays_within_the_amplitude_on_the_ground():
    state, t, covers = _covers()
    lib = _library_rows(state, t)
    ref = sorted(r[:3] for r in covers[False].rows(0))
    nat = sorted(r[:3] for r in covers[True].rows(0))
    again = _covers()[2][True]
    assert sorted(r[:3] for r in again.rows(0)) == nat            # same inputs, same output
    assert nat != ref and len(nat) == len(ref) == covers[True].instances    # moved, none lost, library counts kept
    ground = terrain_ground(t)
    lib_pts = [(g.x, g.y, g.z) for items in lib.values() for g in items]
    moved = 0
    for x, y, z in nat:
        near = [p for p in lib_pts if abs(p[0] - x) <= MAX_JITTER + 1e-4 and abs(p[1] - y) <= MAX_JITTER + 1e-4]
        assert near                                               # within the amplitude of some library point
        assert z == pytest.approx(ground(x, y)[0] + 0.02, abs=1e-4)    # on the surface (flat: 1 m plus the lift)
        moved += 1
    assert moved == len(nat)
    # the spread: no two pieces share a library row any more
    xs = {round(x, 3) for x, _y, _z in nat}
    assert len(xs) > len({round(x, 3) for x, _y, _z in ref}) * 2


def test_jitter_piece_amplitude_follows_the_spacing_and_a_missing_ground_keeps_the_point():
    flat = lambda x, y: (1.0, 1.0)
    for count, limit in ((4, MAX_JITTER), (49, MAX_JITTER), (100, 0.4), (400, 0.25)):
        for k in range(count):
            x, y, z = jitter_piece(flat, 7, 3, -2, k, count, 10.0, 20.0, 1.02, 0.02)
            assert abs(x - 10.0) <= limit + 1e-9 and abs(y - 20.0) <= limit + 1e-9 and z == pytest.approx(1.02)
    assert jitter_piece(flat, 7, 3, -2, 5, 49, 10.0, 20.0, 1.02, 0.02) == jitter_piece(flat, 7, 3, -2, 5, 49, 10.0, 20.0, 1.02, 0.02)
    assert jitter_piece(flat, 8, 3, -2, 5, 49, 10.0, 20.0, 1.02, 0.02) != jitter_piece(flat, 7, 3, -2, 5, 49, 10.0, 20.0, 1.02, 0.02)
    hole = lambda x, y: None if x > 10.0 else (1.0, 1.0)
    pts = [jitter_piece(hole, 7, 0, 0, k, 49, 10.0, 20.0, 1.02, 0.02) for k in range(49)]
    assert (10.0, 20.0, 1.02) in pts and all(p[0] <= 10.0 or p == (10.0, 20.0, 1.02) for p in pts)
    assert jitter_piece(lambda x, y: None, 7, 0, 0, 1, 49, 10.0, 20.0, 1.02, 0.02) == (10.0, 20.0, 1.02)
    slope = lambda x, y: (x * 0.5, 1.0)
    nx, ny, nz = jitter_piece(slope, 7, 0, 0, 3, 49, 10.0, 20.0, 5.02, 0.02)
    assert nz == pytest.approx(5.02 + (nx - 10.0) * 0.5)         # the piece keeps its height above the ground


def test_the_layout_flag_is_parsed_and_defaults_to_natural():
    pytest.importorskip("numpy")
    from pyreborn3d.app import build_parser
    assert build_parser().parse_args([]).grass_layout == "natural"
    assert build_parser().parse_args(["--grass-layout", "reference"]).grass_layout == "reference"
    assert Cover().natural_layout is True


# -- ghost class changes, slots, the store, bad ghosts -------------------------------------------------

def test_a_live_grass_ghost_recreated_as_a_shape_ghost_leaves_the_cover_and_nothing_raises():
    w = World()
    w.terrain = standing_terrain()
    w.apply(GhostCreated(5, 4, GRASS, grass_state(shape_files="a.png")))
    w.apply(GhostCreated(6, 4, GRASS, grass_state(shape_files="b.png", seed=9)))
    now = settle(w.cover, w.terrain, (30.0, 30.0, 1.0))
    other = w.cover.rows(1)
    assert w.cover.drawn > 0 and w.cover.bad_ghosts == 0
    w.apply(GhostCreated(5, 4, SHAPES, grass_state(shape_files="a.png")))       # same index, new class, no delete
    for i in range(50):
        w.cover.step((30.0, 30.0, 1.0), w.terrain, lambda n: True, now + i,       # used to raise on every frame
                     shape_loaded=lambda n: False)
    assert w.cover.bad_ghosts == 0 and w.cover.shape_replicators == 1
    assert w.cover.instances == len(w.cover.rows(1)) == w.cover.drawn > 0       # only the other ghost holds pieces
    assert sorted(w.cover.rows(1)) == sorted(other)                             # and it went on undisturbed


def test_an_index_that_becomes_an_unaccepted_class_leaves_the_cover_even_through_update():
    c = Cover()
    c.update(5, GRASS, grass_state())
    assert c.update(5, "Sun", grass_state()) is False
    assert c.replicators == 0


def test_one_ghost_that_cannot_be_read_is_dropped_and_counted_while_the_others_go_on(monkeypatch):
    c, t = Cover(), standing_terrain()
    c.update(1, GRASS, grass_state(shape_files="a.png"))
    c.update(2, GRASS, grass_state(shape_files="b.png", seed=5))
    real = Cover._apply_ghost

    def flaky(self, index, rep):
        if index == 1:
            raise AttributeError("'ShapeInstance' object has no attribute 'material'")
        return real(self, index, rep)
    monkeypatch.setattr(Cover, "_apply_ghost", flaky)
    settle(c, t, (30.0, 30.0, 1.0))
    assert c.bad_ghosts == 1 and c.replicators == 1 and c.drawn > 0 and c.slot_names == ["b.png"]


def test_a_texture_keeps_its_slot_while_a_ghost_names_it():
    c, t = Cover(), standing_terrain()
    c.update(1, GRASS, grass_state(shape_files="a.png"))
    c.update(2, GRASS, grass_state(shape_files="b.png", seed=3))
    settle(c, t, (30.0, 30.0, 1.0))
    slot_b = [s for s in range(MAX_COVER_TEXTURES) if c.name_of(s) == "b.png"][0]
    rows_b = sorted(c.rows(slot_b))
    c.remove(1)                                                     # a.png is gone; b.png must not renumber
    assert c.name_of(slot_b) == "b.png"
    settle(c, t, (30.0, 30.0, 1.0), t0=100.0)
    assert sorted(c.rows(slot_b)) == rows_b
    c.update(3, GRASS, grass_state(shape_files="c.png", seed=4))
    assert c.name_of(slot_b) == "b.png" and sorted(c.slot_names) == ["b.png", "c.png"]
    settle(c, t, (30.0, 30.0, 1.0), t0=200.0)
    assert sorted(c.rows(slot_b)) == rows_b


def test_a_ghost_that_renames_its_textures_is_read_again_under_the_new_slots():
    c, t = Cover(), standing_terrain()
    c.update(1, GRASS, grass_state(shape_files="a.png,b.png"))
    now = settle(c, t, (30.0, 30.0, 1.0))
    assert len(c.slots) == 2
    c.update(1, GRASS, grass_state(shape_files="b.png,a.png"))       # same placement stream, names swapped
    settle(c, t, (30.0, 30.0, 1.0), t0=now)
    names = {slot: c.name_of(slot) for slot in c.slots}
    assert sorted(names.values()) == ["a.png", "b.png"] and c.drawn == c.instances > 0


def test_slot_store_reuses_freed_chunks_and_draws_only_up_to_the_high_chunk():
    st = SlotStore()
    row = [1.0, 2.0, 3.0, 1.0, 1.0, 0.0, 20.0]
    assert CHUNK == 1                                                # one row a chunk: no padding in a cell's tail
    st.put((1, 0, 0), array_of(row * 4))                              # chunks 0-3
    st.put((1, 1, 0), array_of(row * 2))                              # chunks 4-5
    assert st.used == 6 and st.high == 6
    st.drop((1, 0, 0))
    assert st.used == 2 and st.high == 6                            # the live cell still sits in chunks 4-5
    st.put((1, 2, 0), array_of(row * 5))                              # takes the lowest free chunks first
    assert st.cells[(1, 2, 0)][0] == [0, 1, 2, 3, 6] and st.high == 7
    st.drop((1, 1, 0))
    st.drop((1, 2, 0))
    assert st.used == 0 and st.high == 0                            # everything free: nothing to draw
    assert all(v == 0.0 for v in st.data[0:ROW * CHUNK:ROW][:CHUNK])  # padding rows are zero-scale
    assert st.dirty                                                  # the renderer is told to write the zeros


def array_of(values):
    from array import array
    return array("f", values)


def test_nothing_assumes_a_low_piece_count_a_dense_cover_fills_and_is_applied_by_cell():
    c, t = Cover(), standing_terrain()
    c.update(1, GRASS, grass_state(radius=4, min_objects=50, max_objects=60))
    settle(c, t, (30.0, 30.0, 1.0), steps=300)
    assert c.instances > 2000 and c.drawn == c.instances
    assert c.max_apply_s < 0.05 and c.bad_ghosts == 0


def test_a_shape_ghost_enters_the_stepped_set_only_once_a_shape_is_loaded():
    c, t = Cover(), standing_terrain()
    c.update(1, SHAPES, grass_state(shape_files="bush.3ds"))
    settle(c, t, (30.0, 30.0, 1.0), loaded=lambda n: False, steps=20)
    assert c.instances == 0 and c.last_work == 0 and len(c._set) == 0
    settle(c, t, (30.0, 30.0, 1.0), loaded=lambda n: n == "bush.3ds", steps=40, t0=100.0)
    assert len(c._shape_set) == 1 and len(c._set) == 0 and c.shape_copies > 0 and c.drawn == 0


# -- session requests ----------------------------------------------------------------------------------

def logged_in_session():
    s = Session3D("127.0.0.1", 1, clock=Ticker())
    s.client = FakeClient("127.0.0.1", 1)
    s.client.server_refused = lambda name: False
    s.client.has_file = lambda name: False
    s.tcp_logged_in = True
    return s


def test_grass_texture_names_are_requested_once_with_the_usual_name_checks():
    s = logged_in_session()
    s._note_state_assets(grass_state(shape_files="tuft.png, ../evil.png ,a/b.png,Tuft2.PNG"), GRASS)
    s._note_state_assets(grass_state(shape_files="tuft.png"), GRASS)
    for _ in range(20):
        s._pump_assets()
        s.client.pending.clear()
    assert s.client.requested == ["tuft.png", "Tuft2.PNG"]


def test_shape_replicator_files_are_not_requested():
    s = logged_in_session()
    s._note_state_assets(grass_state(shape_files="bush.3ds"), SHAPES)
    assert s.assets_wanted == []


# -- GL (skipped without numpy, moderngl, pygame or an EGL context) ---------------------------------

def _gl_modules():
    pytest.importorskip("numpy")
    pytest.importorskip("moderngl")
    pytest.importorskip("pygame")


def _egl_context():
    from .test_pyreborn3d_render import _egl_context as ctx
    return ctx()


def test_card_mesh_is_two_crossed_upright_quads():
    _gl_modules()
    from pyreborn3d.render.grass import card_mesh
    verts, idx = card_mesh()
    assert len(verts) == 8 and len(idx) == 12 and idx.max() < 8
    assert set(verts[:, 1]) == {0.0, 1.0} and set(verts[:, 4]) == {0.0, 1.0}


def test_upload_writes_everything_once_then_only_the_dirty_chunks():
    _gl_modules()
    from pyreborn3d.render.grass import GrassDraw
    ctx = _egl_context()
    g = GrassDraw(ctx)
    try:
        c, t = Cover(), standing_terrain()
        c.update(1, GRASS, grass_state(radius=6, min_objects=20, max_objects=20))
        now = settle(c, t, (30.0, 30.0, 1.0), steps=80)
        assert c.drawn > 0
        assert g.upload(c) is True and g.uploads == 1
        full = g.bytes_written
        assert full >= c.drawn * ROW * 4
        assert g.upload(c) is False and g.uploads == 1             # nothing changed: nothing is written
        store = c.slots[0]
        assert not store.dirty and store.capacity == g._slots[0].chunks
        for i in range(30):                                        # walk: a few cells come and go
            c.step((30.0 + i * 0.5, 30.0, 1.0), t, lambda n: True, now + i * 0.02)
        assert g.upload(c) is True
        assert 0 < g.bytes_written - full < full / 2               # a partial write, not the whole buffer
        c.remove(1)
        assert g.upload(c) is False and g._slots == {}             # a slot with no ghost is released
    finally:
        g.release()


def test_offscreen_draw_puts_grass_pixels_on_the_screen():
    _gl_modules()
    from pyreborn3d.render import space
    from pyreborn3d.render.renderer import OffscreenTarget, Renderer
    ctx = _egl_context()
    r = Renderer(ctx)
    r.gpu.store = SimpleNamespace(want=lambda *a: None, take=lambda: None, close=lambda: None)   # lookups need a store
    target = OffscreenTarget(ctx, (160, 120), samples=1)
    try:
        w = World()
        w.terrain = standing_terrain()
        w.apply(GhostCreated(1, 4, GRASS, grass_state(radius=3, scale_min=(3.0, 3.0, 3.0), scale_max=(3.0, 3.0, 3.0))))
        tex = ctx.texture((2, 2), 4, bytes([30, 200, 30, 255]) * 4)       # opaque green
        r.gpu.textures["tuft"] = (tex, 16)
        r.update_terrain(w.terrain, (30.0, 30.0))
        cam = space.Camera(position=(30.0, 22.0, 2.5), yaw=0.0, pitch=-0.2, fov_degrees=90.0)
        for _ in range(6):
            r.update_cover(w, (30.0, 22.0))
        r.render(w, cam, (160, 120), target.draw_target)
        assert r.grass.pieces_drawn > 0 and r.grass.draw_calls == 1
    finally:
        target.release()
        r.release()


# -- randomised models against a simulated GPU buffer (skipped without numpy, moderngl or pygame; no GL context) -----

class _FakeBuffer:
    def __init__(self, reserve=0, data=None):
        self.b = bytearray(data if data is not None else b"\x00" * reserve)

    def write(self, data, offset=0):
        data = bytes(data)
        assert offset + len(data) <= len(self.b), "write past the end of the buffer"
        self.b[offset:offset + len(data)] = data

    def release(self):
        pass


class _FakeContext:
    """Just enough of a moderngl context for :class:`GrassDraw` to build and upload: buffers are byte arrays."""

    def program(self, **kw):
        return {}

    def buffer(self, data=None, reserve=0):
        return _FakeBuffer(reserve, data)

    def vertex_array(self, *a, **kw):
        return SimpleNamespace(release=lambda: None)


def test_slot_stores_through_the_upload_equal_the_rows_put_in_over_random_edits():
    """Random put/drop/slot removal against a model of the rows; after an upload the simulated GPU buffer (read back
    up to ``high`` chunks, the draw range) holds exactly the model's rows."""
    _gl_modules()
    import random
    import numpy as np
    from collections import Counter
    from array import array
    from pyreborn3d.render.grass import GrassDraw
    rng = random.Random(11)
    draw = GrassDraw(_FakeContext())
    cover = SimpleNamespace(slots={})
    truth = {}
    for step in range(2000):
        slot = rng.randrange(4)
        if rng.random() < 0.03 and slot in cover.slots:            # a slot goes (its texture is gone), and may come back
            del cover.slots[slot]
            truth.pop(slot, None)
            continue
        store = cover.slots.setdefault(slot, SlotStore())
        model = truth.setdefault(slot, {})
        key = (rng.randrange(3), rng.randrange(-20, 20), rng.randrange(-20, 20))
        if rng.random() < 0.55:
            n = rng.choice([0, 1, 2, 7, 8, 9, 15, 16, 17, 50, 100])
            rows = [(rng.random() * 100, rng.random() * 100, rng.random(), 0.5 + rng.random(), 0.5 + rng.random(),
                     rng.random(), 12.0) for _ in range(n)]
            store.put(key, array("f", [v for r in rows for v in r]))
            if n:
                model[key] = [tuple(float(np.float32(v)) for v in r) for r in rows]
            else:
                model.pop(key, None)
        else:
            store.drop(key)
            model.pop(key, None)
        if rng.random() < 0.7:                                     # the renderer does not upload every step
            draw.upload(cover)
            for s, st in cover.slots.items():
                raw = np.frombuffer(bytes(draw._slots[s].inst.b), dtype=np.float32).reshape(-1, ROW)[:st.high * CHUNK]
                got = Counter(tuple(float(v) for v in r) for r in raw if r[3] or r[4])
                assert got == Counter(r for rows in truth[s].values() for r in rows), (step, s)
                assert st.used == sum(len(v) for v in truth[s].values())


def test_cover_rows_on_the_simulated_gpu_equal_all_pieces_of_all_current_cells_over_random_changes():
    """The reference layout against ``CoverSet.cells`` under random create/update/delete, class flips, texture loads and
    evictions, terrain changes, walking and jumps: what the GPU would draw is every piece of every held cell."""
    _gl_modules()
    import random
    import numpy as np
    from collections import Counter
    from pyreborn3d import sanitize
    from pyreborn3d.render.grass import GrassDraw
    rng = random.Random(5)
    draw = GrassDraw(_FakeContext())
    w = World()
    w.cover.natural_layout = False
    t = w.terrain
    t.square_size = 2
    for cy in range(16):
        for cx in range(16):
            c = TerrainChunk()
            c.heights = [8 + (cx + cy) % 3] * 256
            t.set_chunk(cx, cy, c)
    tex = ["a.png", "b.png", "c.png", "d.png", "e.png", "f.png", "g.png", "h.png", "i.png", "j.png"]
    loaded = set(tex[:7])
    classes = [GRASS, "DynamicGrass", SHAPES]

    def state():
        names = ",".join(rng.sample(tex + ["../x.png"], rng.randint(1, 3)))
        return ReplicatorState(init=True, seed=rng.randrange(5), shape_files=names, radius=rng.randint(1, 3),
                               min_objects=rng.randint(0, 5), max_objects=rng.randint(0, 12), box_min=(-500, -500, -100),
                               box_max=(500, 500, 100), scale_min=(1, 1, 1), scale_max=(2, 2, 2), allow_terrain=True,
                               allowed_slope=90)

    def is_loaded(name):
        return sanitize.image_key(name) in {sanitize.image_key(x) for x in loaded}

    def expected():
        cov, out = w.cover, {}
        for idx in cov._live:
            if cov._reps[idx][0] == SHAPES:
                continue                       # shape copies are not rows of a slot store
            slots = cov._slots_of.get(idx, [])
            fade = max(1, min(cover_mod.MAX_RADIUS, int(cov._reps[idx][1].radius))) * CELL + CELL / 2.0
            for items in cov._set.cells(idx).values():
                for gi in items:
                    s = slots[gi.material] if 0 <= gi.material < len(slots) else -1
                    if s >= 0:
                        row = (gi.x, gi.y, gi.z, min(gi.scale_x, cover_mod.MAX_PIECE_SCALE),
                               min(gi.scale_y, cover_mod.MAX_PIECE_SCALE), gi.yaw, fade)
                        out.setdefault(s, Counter())[tuple(float(np.float32(v)) for v in row)] += 1
        return {s: c for s, c in out.items() if c}

    def gpu():
        out = {}
        for s, store in w.cover.slots.items():
            raw = np.frombuffer(bytes(draw._slots[s].inst.b), dtype=np.float32).reshape(-1, ROW)[:store.high * CHUNK]
            rows = Counter(tuple(float(v) for v in r) for r in raw if r[3] or r[4])
            if rows:
                out[s] = rows
        return out

    pos, now, checks, nonempty = [40.0, 40.0], 0.0, 0, 0
    for i in range(3000):
        r, idx = rng.random(), rng.randrange(1, 7)
        if r < 0.12:
            w.apply(GhostCreated(idx, 4, rng.choice(classes), state()))
        elif r < 0.2:
            w.apply(GhostUpdated(idx, 4, w.class_by_ghost.get(idx, "DynamicGrass"), state()))
        elif r < 0.25:
            w.apply(GhostDeleted(idx))
        elif r < 0.28:
            w.apply(GhostCreated(idx, 4, "Sun", None))
        elif r < 0.31:
            loaded.symmetric_difference_update({rng.choice(tex)})
        elif r < 0.34:
            c = TerrainChunk()
            c.heights = [rng.randrange(20)] * 256
            t.set_chunk(rng.randrange(16), rng.randrange(16), c)
        elif r < 0.6:
            pos[0] += rng.uniform(-3, 3)
            pos[1] += rng.uniform(-3, 3)
        elif r < 0.62:
            pos[0], pos[1] = rng.uniform(-200, 200), rng.uniform(-200, 200)
        w.cover.step((pos[0], pos[1], 1.0), t, is_loaded, now)
        now += 1 / 60
        if rng.random() < 0.8:
            draw.upload(w.cover)
            held = expected()
            assert held == gpu(), i
            checks += 1
            nonempty += bool(held)
    assert checks > 2000 and nonempty > 1000 and w.cover.bad_ghosts == 0 and w.cover.restarts > 0


# -- shape replicators: placed copies drawn through the shape path -------------------------------------------------

def shape_state(**kw):
    base = dict(shape_files="bush.3ds", radius=2, min_objects=6, max_objects=6, offset_z=0.5,
                rotate_min=(0.0, 0.0, 0.0), rotate_max=(0.0, 0.0, 90.0))
    base.update(kw)
    return grass_state(**base)


def test_shape_row_refuses_a_non_finite_position_and_tames_hostile_turns_and_sizes():
    from reborn_protocol.link3d.replicate import ShapeInstance
    from pyreborn3d.cover import MAX_SHAPE_SCALE, shape_row
    nan, inf = float("nan"), float("inf")
    assert shape_row(ShapeInstance(nan, 0.0, 0.0, "a.3ds", 0, (0, 0, 0), (1, 1, 1))) is None
    assert shape_row(ShapeInstance(0.0, inf, 0.0, "a.3ds", 0, (0, 0, 0), (1, 1, 1))) is None
    row = shape_row(ShapeInstance(1.0, 2.0, 3.0, "a.3ds", 0, (nan, 5.0, inf), (1e6, -1e9, 2.0)))
    assert row == ("a.3ds", 1.0, 2.0, 3.0, 0.0, 5.0, 0.0, MAX_SHAPE_SCALE, -MAX_SHAPE_SCALE, 2.0)
    row = shape_row(ShapeInstance(1.0, 2.0, 3.0, "a.3ds", 0, (0, 0, 0), (nan, 1.0, 1.0)))
    assert row[7:] == (0.0, 0.0, 0.0)                 # one bad axis: the unit-scale marker, not a half-bad scale


def test_a_shape_ghost_places_copies_of_its_named_shape_on_the_ground_once_the_shape_is_loaded():
    c, t = Cover(), standing_terrain()
    c.update(1, SHAPES, shape_state())
    settle(c, t, (30.0, 30.0, 1.0), shape_loaded=lambda n: False)
    assert c.shape_copies == 0 and c.nearest_shapes((30.0, 30.0), 100, 1000.0) == []     # nothing loaded, no work
    settle(c, t, (30.0, 30.0, 1.0), shape_loaded=lambda n: n == "bush.3ds", t0=100.0)
    rows = c.nearest_shapes((30.0, 30.0), 10 ** 6, 10 ** 6)
    assert len(rows) == c.shape_copies > 0 and c.instances == c.shape_copies and c.drawn == 0
    assert all(r[0] == "bush.3ds" and abs(r[3] - 1.5) < 1e-9 for r in rows)             # ground 1 m + offset_z 0.5
    assert all(abs(r[1] - 30.0) <= 8.0 * (2 + 1) and abs(r[2] - 30.0) <= 8.0 * (2 + 1) for r in rows)   # radius 2 block
    assert all(0.0 <= r[6] <= 90.0 for r in rows) and len({r[6] for r in rows}) > 1      # the drawn turn about z


def test_only_loaded_names_of_the_list_are_placed_and_the_list_is_capped_and_cleaned():
    asked = set()

    def loaded(n):
        asked.add(n)
        return n == "a.3ds"
    c, t = Cover(), standing_terrain()
    names = ["a.3ds", "../evil.3ds", "b.3ds"] + ["x%d.3ds" % i for i in range(200)]
    c.update(1, SHAPES, shape_state(shape_files=",".join(names), min_objects=10, max_objects=10))
    settle(c, t, (30.0, 30.0, 1.0), shape_loaded=loaded)
    rows = c.nearest_shapes((30.0, 30.0), 10 ** 6, 10 ** 6)
    assert rows and {r[0] for r in rows} == {"a.3ds"}
    assert "../evil.3ds" not in asked and "_" not in asked                       # a bad name is never looked up
    assert len(asked) <= cover_mod.MAX_SHAPE_NAMES                               # and a long list is cut off


def test_shape_copies_held_are_capped_whatever_the_ghost_asks_for():
    c, t = Cover(), standing_terrain()
    c.update(1, SHAPES, shape_state(radius=40, min_objects=20, max_objects=20))      # 81 x 81 cells of 20: far over the cap
    now = 0.0
    for _ in range(400):
        c.step((0.0, 0.0, 1.0), t, lambda n: True, now)
        now += 1.0
        assert c.shape_copies <= cover_mod.MAX_SHAPE_ROWS
    assert c.shape_copies > 0 and c.instances == c.shape_copies          # the library is the one place the cap applies
    assert len(c.nearest_shapes((0.0, 0.0), 10 ** 6, 10 ** 6)) == c.shape_copies


def test_nearest_shapes_are_nearest_first_limited_and_cut_by_distance():
    c, t = Cover(), standing_terrain()
    c.update(1, SHAPES, shape_state(radius=4))
    settle(c, t, (30.0, 30.0, 1.0))
    rows = c.nearest_shapes((30.0, 30.0), 10 ** 6, 10 ** 6)
    d = [math.hypot(r[1] - 30.0, r[2] - 30.0) for r in rows]
    assert d == sorted(d) and len(rows) > 12
    assert c.nearest_shapes((30.0, 30.0), 5, 10 ** 6) == rows[:5]
    near = c.nearest_shapes((30.0, 30.0), 10 ** 6, 10.0)
    assert 0 < len(near) < len(rows) and all(math.hypot(r[1] - 30.0, r[2] - 30.0) <= 10.0 for r in near)
    assert c.nearest_shapes((float("nan"), 0.0), 10, 10.0) == [] and c.nearest_shapes((30.0, 30.0), 0, 10.0) == []


def test_removing_or_reclassing_a_shape_ghost_drops_its_copies():
    w = World()
    w.terrain = standing_terrain()
    w.apply(GhostCreated(3, 4, SHAPES, shape_state()))
    settle(w.cover, w.terrain, (30.0, 30.0, 1.0))
    assert w.cover.shape_copies > 0
    w.apply(GhostDeleted(3))
    assert w.cover.shape_copies == 0 and w.cover.nearest_shapes((30.0, 30.0), 100, 1000.0) == []
    w.apply(GhostCreated(3, 4, SHAPES, shape_state()))
    settle(w.cover, w.terrain, (30.0, 30.0, 1.0), t0=500.0)
    assert w.cover.shape_copies > 0
    w.apply(GhostCreated(3, 4, "Sun", None))                          # the index holds another class now
    assert w.cover.shape_copies == 0 and w.cover.shape_replicators == 0


def test_a_hostile_shape_ghost_cannot_put_a_non_finite_or_huge_copy_in_the_rows():
    c, t = Cover(), standing_terrain()
    nan = float("nan")
    c.update(1, SHAPES, shape_state(scale_min=(1e6, 1e6, 1e6), scale_max=(1e9, 1e9, 1e9),
                                    rotate_min=(nan, -1e30, 0.0), rotate_max=(1e30, nan, 1e9), offset_z=1e30))
    settle(c, t, (30.0, 30.0, 1.0))
    assert c.bad_ghosts == 0
    for r in c.nearest_shapes((30.0, 30.0), 10 ** 6, 10 ** 6):
        assert all(math.isfinite(v) for v in r[1:])
        assert all(abs(v) <= cover_mod.MAX_SHAPE_SCALE for v in r[7:])


def test_a_fresh_fill_draws_exactly_the_pieces_it_holds_no_padding_rows():
    """Before 2026-12-04 each cell's tail was padded to 8 rows: nine pieces a cell drew 16 instances (+78 %)."""
    c, t = Cover(), standing_terrain()
    c.update(1, GRASS, grass_state(radius=4, min_objects=9, max_objects=9))
    settle(c, t, (30.0, 30.0, 1.0), steps=120)
    st = c.slots[0]
    assert st.used > 0 and st.high * CHUNK == st.used


def test_replica_rotation_is_z_then_y_then_x_in_the_engines_sense():
    np = pytest.importorskip("numpy")
    from pyreborn3d.render import space
    r = space.replica_rotation((10.0, 20.0, 30.0))
    want = (space.axis_angle_matrix((0, 0, 1), math.radians(30)) @ space.axis_angle_matrix((0, 1, 0), math.radians(20))
            @ space.axis_angle_matrix((1, 0, 0), math.radians(10)))
    assert np.allclose(r, want)
    swapped = (space.axis_angle_matrix((1, 0, 0), math.radians(10)) @ space.axis_angle_matrix((0, 1, 0), math.radians(20))
               @ space.axis_angle_matrix((0, 0, 1), math.radians(30)))
    assert not np.allclose(r, swapped)                                          # the order matters
    assert np.allclose(space.replica_rotation((0.0, 0.0, 90.0)) @ np.array([0.0, 1.0, 0.0]), (1.0, 0.0, 0.0), atol=1e-9)
    model, normal = space.replica_matrices((1.0, 2.0, 3.0), (0, 0, 0), (0.0, 0.0, 0.0))     # (0, 0, 0): unit scale
    assert np.allclose(model, np.array([[1, 0, 0, 1], [0, 1, 0, 2], [0, 0, 1, 3], [0, 0, 0, 1]], dtype=float))
    model, normal = space.replica_matrices((0, 0, 0), (0, 0, 0), (2.0, 4.0, 8.0))
    assert np.allclose(np.diag(model)[:3], (2, 4, 8)) and np.allclose(np.diag(normal), (0.5, 0.25, 0.125))


def _cube_shape(r):
    import numpy as np
    from pyreborn3d.render.gpu_assets import ShapeGL, ShapePart
    from pyreborn3d.render.shapes import box_mesh
    verts, idx = box_mesh(2.0)
    part = ShapePart(r.ctx, r.shape_prog, verts[:, :3], verts[:, 3:6], np.zeros((len(verts), 2), dtype=np.float32),
                     idx, (0.9, 0.1, 0.1), "")
    return ShapeGL([part], ((-1, -1, -1), (1, 1, 1)))


def test_offscreen_render_draws_shape_replicator_copies_under_the_shared_budget(monkeypatch):
    _gl_modules()
    import numpy as np
    from pyreborn3d.render import renderer as R, space
    from pyreborn3d.render.renderer import OffscreenTarget, Renderer
    ctx = _egl_context()
    r = Renderer(ctx)
    r.gpu.store = SimpleNamespace(want=lambda *a: None, take=lambda: None, close=lambda: None)
    r.gpu.shapes["bush.3ds"] = _cube_shape(r)
    target = OffscreenTarget(ctx, (160, 120), samples=1)
    try:
        w = World()
        w.terrain = standing_terrain()
        r.update_terrain(w.terrain, (30.0, 30.0))
        cam = space.Camera(position=(30.0, 14.0, 3.0), yaw=0.0, pitch=-0.2, fov_degrees=90.0)

        def frame():
            for _ in range(8):
                r.update_cover(w, (30.0, 22.0))
            r.render(w, cam, (160, 120), target.draw_target)
            return np.frombuffer(target.read_rgb(), dtype=np.uint8).reshape(120, 160, 3).copy()

        bare = frame()
        assert r.replicas_drawn == 0
        w.apply(GhostCreated(1, 4, SHAPES, shape_state(radius=3, min_objects=8, max_objects=8,
                                                      rotate_max=(0.0, 0.0, 0.0))))
        with_cover = frame()
        assert w.cover.shape_copies > 0 and r.replicas_drawn > 0
        assert r.draw_calls >= r.replicas_drawn and r.shapes_drawn >= r.replicas_drawn
        wc = with_cover.astype(int)
        red = (wc[..., 0] > 30) & (wc[..., 0] > 3 * wc[..., 1]) & (wc[..., 0] > 3 * wc[..., 2])      # unlit: a dark red
        assert red.sum() > 50 and (bare != with_cover).any()                 # cubes show on the screen
        monkeypatch.setattr(R, "MAX_DRAW_CALLS", 0)                          # the objects' budget is spent: none drawn
        frame()
        assert r.replicas_drawn == 0
        monkeypatch.setattr(R, "MAX_DRAW_CALLS", 2048)
        monkeypatch.setattr(R, "MAX_REPLICA_DRAWS", 3)
        frame()
        assert r.replicas_drawn == 3
        w.apply(GhostDeleted(1))
        monkeypatch.setattr(R, "MAX_REPLICA_DRAWS", 512)
        frame()
        assert r.replicas_drawn == 0
    finally:
        target.release()
        r.release()


# -- review fixes: the shape set's cap, the grass's share, the shape-name cap, the nearest cache, the free list -------

def _near_count(c, x, y, dist=20.0):
    return len(c.nearest_shapes((x, y), 10 ** 6, dist))


def test_a_walking_player_keeps_the_nearest_copies_when_the_cap_is_hit():
    """One honest ghost (radius 10, 20 a cell: 8820 copies) is over the 4096 cap. The held copies follow the player."""
    def shape20():
        return shape_state(radius=10, min_objects=20, max_objects=20, offset_z=0.0)
    c, t = Cover(), standing_terrain()
    c.update(1, SHAPES, shape20())
    fresh, t2 = Cover(), standing_terrain()
    fresh.update(1, SHAPES, shape20())
    settle(fresh, t2, (0.0, 0.0, 1.0), steps=60)
    want = _near_count(fresh, 0.0, 0.0)
    assert want > 300
    now, x, counts = 0.0, -100.0, []
    for _ in range(60):
        c.step((x, 0.0, 1.0), t, lambda n: True, now)
        now += 1
    while x < 100.0:
        x += 0.5
        for _ in range(3):
            c.step((x, 0.0, 1.0), t, lambda n: True, now)
            now += 1
        if x % 20 == 0:
            counts.append(_near_count(c, x, 0.0))
            assert c.shape_copies <= cover_mod.MAX_SHAPE_ROWS
    assert min(counts) >= 0.9 * want, (counts, want)         # was 394, 49, 0 as the player left the first cells behind
    c2, t3 = Cover(), standing_terrain()
    c2.update(1, SHAPES, shape_state(radius=40, min_objects=20, max_objects=20, offset_z=0.0))   # block far wider than the cap
    jumps = []
    for jx in (-100.0, -30.0, 40.0):                         # 70 m a stop: the cells held before are still in the block
        settle(c2, t3, (jx, 0.0, 1.0), steps=60, t0=1000.0 * (len(jumps) + 1))
        jumps.append(_near_count(c2, jx, 0.0))
    assert min(jumps) >= 0.9 * want, (jumps, want)


def test_shape_copies_do_not_take_the_grass_share_of_the_library_total():
    def drawn(shape_on):
        c, t = Cover(), standing_terrain()
        if shape_on:
            c.update(1, SHAPES, shape_state(radius=64, min_objects=20, max_objects=20,
                                            box_min=(-10000, -10000, -100), box_max=(10000, 10000, 100)))
        c.update(2, GRASS, grass_state(radius=12, min_objects=40, max_objects=40))
        settle(c, t, (30.0, 30.0, 1.0), steps=1500)
        return c.drawn, c.shape_copies
    alone, _ = drawn(False)
    beside, copies = drawn(True)
    assert copies > 3000 and alone > 10000
    assert beside == alone                                    # the hostile shape ghost takes none of the grass's room


def test_a_shape_ghost_cannot_slow_the_grass_filling_below_its_share():
    """Grass steps first with the budget less the shapes' reserve: slower than alone, never starved."""
    def first_steps(shape_on):
        c, t = Cover(), standing_terrain()
        if shape_on:
            c.update(1, SHAPES, shape_state(radius=40, min_objects=20, max_objects=20))
        c.update(2, GRASS, grass_state(radius=8, min_objects=30, max_objects=30))
        out = []
        for i in range(25):
            c.step((30.0, 30.0, 1.0), t, lambda n: True, float(i))
            out.append(c.drawn)
        return out
    with_shapes, alone = first_steps(True), first_steps(False)
    assert with_shapes[-1] >= 0.4 * alone[-1] > 0 and with_shapes == sorted(with_shapes) and with_shapes[-1] > with_shapes[5]


def test_replicators_name_at_most_eight_shapes_over_all_ghosts_and_never_ask_for_the_rest():
    asked = set()

    def loaded(n):
        asked.add(n)
        return True
    c, t = Cover(), standing_terrain()
    for g in range(3):
        c.update(g + 1, SHAPES, shape_state(shape_files=",".join("s%d_%d.3ds" % (g, i) for i in range(30)), seed=g))
    settle(c, t, (30.0, 30.0, 1.0), shape_loaded=loaded)
    assert len(asked) <= cover_mod.MAX_REPLICA_SHAPES == 8
    assert asked <= {"s0_%d.3ds" % i for i in range(8)} and c.shape_keys == {n.lower() for n in asked} | c.shape_keys
    assert len(c.shape_keys) == 8 and c.shape_names_refused == 90 - 8
    c.remove(1)                                              # a released name makes room for another ghost's
    assert c.shape_keys == {"s1_%d.3ds" % i for i in range(8)} and c.shape_names_refused == 60 - 8


def test_the_renderers_shape_store_keeps_replicator_shapes_apart_from_object_shapes(monkeypatch):
    _gl_modules()
    from pyreborn3d.render import gpu_assets as G
    monkeypatch.setattr(G, "ShapePart", lambda *a: SimpleNamespace(release=lambda: None))
    monkeypatch.setattr(G, "shape_texture_names", lambda shape: [])
    released = []
    gpu = G.GpuAssets.__new__(G.GpuAssets)
    gpu.ctx = gpu.prog = None
    gpu.shapes = G.OrderedDict()
    gpu._failed_shapes, gpu.texture_sink, gpu.replica_keys = set(), None, {"r0.3ds", "r1.3ds"}

    def shape_with(name):
        part = SimpleNamespace(positions=0, normals=0, uvs=0, indices=0, material=0)
        return SimpleNamespace(parts=[part], materials=[SimpleNamespace(color=(1, 1, 1), texture="")],
                               bounds_min=0, bounds_max=0, name=name)
    monkeypatch.setattr(G.ShapeGL, "release", lambda self: released.append(1))
    for key in ("r0.3ds", "r1.3ds"):
        gpu._add_shape(key, shape_with(key))
    for i in range(G.MAX_SHAPES):                                 # a full scene of object shapes
        gpu._add_shape("o%d.3ds" % i, shape_with(i))
    assert "r0.3ds" in gpu.shapes and "r1.3ds" in gpu.shapes and len(gpu.shapes) == G.MAX_SHAPES + 2 and not released
    gpu._add_shape("extra.3ds", shape_with("x"))                  # the LRU object shape goes, not a replicator's
    assert "o0.3ds" not in gpu.shapes and "r0.3ds" in gpu.shapes and len(released) == 1
    assert len(gpu.shapes) == G.MAX_SHAPES + 2


def test_nearest_shapes_is_cached_in_a_cell_and_not_scanned_when_the_budget_is_spent(monkeypatch):
    c, t = Cover(), standing_terrain()
    c.update(1, SHAPES, shape_state(radius=4))
    settle(c, t, (30.0, 30.0, 1.0))
    first = c.nearest_shapes((30.0, 30.0), 50, 1000.0)
    assert c.nearest_shapes((31.0, 30.5), 50, 1000.0) is first           # same cell, nothing changed: no rescan
    assert c.nearest_shapes((30.0 + 2 * CELL, 30.0), 50, 1000.0) is not first
    c.remove(1)
    assert c.nearest_shapes((30.0, 30.0), 50, 1000.0) == []              # a change invalidates it
    _gl_modules()
    from pyreborn3d.render import renderer as R
    r = R.Renderer.__new__(R.Renderer)
    r.replicas_drawn, r.draw_calls, r._objects_started = 0, R.MAX_DRAW_CALLS, 0.0
    called = []
    world = SimpleNamespace(cover=SimpleNamespace(shape_copies=5, nearest_shapes=lambda *a: called.append(a) or []))
    r._draw_replicas(world, [0.0, 0.0, 0.0])
    assert called == []                                                   # the budget check comes before the scan


def test_dropping_every_row_of_a_big_store_leaves_no_stale_free_list():
    import time
    st = SlotStore()
    row = array_of([1.0, 2.0, 3.0, 1.0, 1.0, 0.0, 20.0])
    for i in range(2000):
        st.put((1, i, 0), array_of(list(row) * 10))
    for i in range(2000):
        st.drop((1, i, 0))
    assert st.high == 0 and st.used == 0
    assert st._free == [] and st._free_set == set()
    began = time.perf_counter()
    st.put((2, 0, 0), array_of(list(row) * 10))
    assert time.perf_counter() - began < 0.05 and st.cells[(2, 0, 0)][0] == list(range(10))


def _both_kinds():
    c, t = Cover(), standing_terrain()
    c.update(1, SHAPES, shape_state(radius=40, min_objects=20, max_objects=20))
    c.update(2, GRASS, grass_state(radius=12, min_objects=40, max_objects=40))
    return c, t


def test_a_step_with_both_kinds_never_costs_more_than_its_budget():
    c, t = _both_kinds()
    for i in range(400):
        budget = cover_mod.STEP_BUDGET if c._filling else cover_mod.STEADY_BUDGET
        c.step((30.0 + (i % 7) * 9.0, 30.0, 1.0), t, lambda n: True, float(i))
        assert c.last_work <= budget, (i, c.last_work, budget)


def test_neither_kind_is_starved_when_the_budget_fits_only_one_step():
    c, t = _both_kinds()
    seen = []
    for i in range(3):
        c.step((30.0, 30.0, 1.0), t, lambda n: True, float(i))          # both go live
    start = (c.drawn, c.shape_copies)
    for i in range(3, 61):
        c._filling = False                                  # the steady budget: the library's minimum step is all of it
        c.step((30.0, 30.0, 1.0), t, lambda n: True, float(i))
        assert c.last_work <= cover_mod.STEADY_BUDGET
        if i in (20, 60):
            seen.append((c.drawn, c.shape_copies))
    assert seen[0][0] > start[0] and seen[0][1] > start[1]   # both kinds made progress on the steady budget
    assert seen[1][0] > seen[0][0] and seen[1][1] > seen[0][1]    # and both keep going


def test_names_that_can_never_load_do_not_take_one_of_the_eight_places():
    c, t = Cover(), standing_terrain()
    c.update(1, SHAPES, shape_state(shape_files=",".join("a%d.png" % i for i in range(12)) + ",c.txt,../x.3ds"))
    assert c.shape_keys == set() and c.shape_names_refused == 13          # no shape extension, a path: refused at once
    c.update(2, SHAPES, shape_state(shape_files="bush.3ds, Rock.DTS", seed=2))
    assert c.shape_keys == {"bush.3ds", "rock.dts"}
    asked = set()
    settle(c, t, (30.0, 30.0, 1.0), shape_loaded=lambda n: asked.add(n) or True)
    assert asked == {"bush.3ds", "Rock.DTS"} and c.shape_copies > 0


def test_both_kinds_progress_in_every_frame_while_both_are_filling():
    """With a budget that fits both (the filling one), neither kind skips a frame: the shapes' reserve is real."""
    c, t = _both_kinds()
    for i in range(3):                                            # the first frames include the terrain's one restart
        c.step((30.0, 30.0, 1.0), t, lambda n: True, float(i))
    last = (c.drawn, c.shape_copies)
    for i in range(3, 14):
        c.step((30.0, 30.0, 1.0), t, lambda n: True, float(i))
        now = (c.drawn, c.shape_copies)
        assert now[0] > last[0] and now[1] > last[1], (i, last, now)
        last = now


def test_an_idle_kind_gives_its_reserve_to_the_busy_one():
    t = standing_terrain()
    alone = Cover()
    alone.update(2, GRASS, grass_state(radius=30, min_objects=100, max_objects=100))
    beside = Cover()
    beside.update(1, SHAPES, shape_state(radius=1, min_objects=1, max_objects=1))
    settle(beside, t, (30.0, 30.0, 1.0), steps=20)                       # the shape ghost has finished
    assert beside._shapes_done
    beside.update(2, GRASS, grass_state(radius=30, min_objects=100, max_objects=100))
    a, b = [], []
    for i in range(10):
        alone.step((30.0, 30.0, 1.0), t, lambda n: True, float(i))
        beside.step((30.0, 30.0, 1.0), t, lambda n: True, 100.0 + i)
        a.append(alone.last_work)
        b.append(beside.last_work)
    assert min(b[1:]) >= 0.9 * min(a[1:]) > 0, (a, b)         # was half: the reserve went unused


def test_removing_the_last_ghost_of_a_kind_returns_the_budget_to_steady():
    c, t = Cover(), standing_terrain()
    c.update(1, SHAPES, shape_state(radius=30, min_objects=20, max_objects=20))
    c.update(2, GRASS, grass_state(radius=4))
    c.step((30.0, 30.0, 1.0), t, lambda n: True, 0.0)
    assert not c._shapes_done                                  # the shape ghost is still filling
    c.remove(1)
    settle(c, t, (30.0, 30.0, 1.0), steps=200, t0=1.0)
    assert c._shapes_done and c._filling is False
