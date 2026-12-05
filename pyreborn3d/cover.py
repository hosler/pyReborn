"""Replicator ground cover for the client: the world model's side of grass (no graphics imports).

The server's replicator ghosts say where cover grows; ``reborn_protocol.link3d.replicate`` turns one into
instances a little at a time (:class:`~reborn_protocol.link3d.replicate.CoverSet`). :class:`Cover` holds the
accepted ghosts, steps the set once per frame against the terrain, and keeps the instances as flat float rows
per texture slot for the renderer to upload (:mod:`pyreborn3d.render.grass`).

* Both kinds are placed. Grass becomes rows in the slot stores (instanced cards, see below). A shape replicator
  becomes a tuple of sanitised copies per cell (:data:`MAX_SHAPE_ROWS` held over all ghosts, in a set of their own so
  they never take the grass's share of the library total, the cells nearest the control object kept; at most
  :data:`MAX_SHAPE_NAMES` names read from a ghost's list, a copy's scale clamped to :data:`MAX_SHAPE_SCALE`),
  which the renderer draws through the ordinary shape path, nearest first (:meth:`Cover.nearest_shapes`). Both
  kinds share the one library work budget per step. A ghost index that changes class loses its old entry first.
  Placement follows third-party/graal-client-repro/common/cpp/graal3dengine/render/replicate.cpp (the library
  port of it); the turn and scale of a copy are applied by the renderer.
* Limits (the server is untrusted): at most :data:`MAX_REPLICATORS` ghosts, :data:`MAX_COVER_TEXTURES`
  distinct textures over all of them, :data:`MAX_NAMES` names read from one ghost, the library's own
  instance total, and one bounded ``CoverSet.step`` per frame. A ghost whose textures are not loaded is not
  stepped at all (the placer would do work nothing draws), and one whose texture never loads draws nothing. A
  ghost whose rows cannot be built is dropped and counted (``bad_ghosts``), never raised out of the frame.
* Per-cell data: each frame applies only what ``CoverSet.changed`` reports per ghost, so the cost follows the
  cells the placer added or dropped, not the cells held. A :class:`SlotStore` per texture slot keeps rows in
  fixed-size chunks (:data:`CHUNK` rows; a cell takes as many as it needs, the tail padded with zero-scale rows),
  frees the chunks of a dropped cell for the next cell, and records which chunks changed, so the renderer
  writes only those. A piece's fade near the radius edge is computed by the vertex shader from the control
  position, so the rows never depend on where the player stands. A texture keeps its slot number while any ghost
  names it, so the rows already uploaded never change slot.
* Layout: the reference client places a cell's pieces on a regular sub-grid (no random offset; only yaw, tilt and
  scale are random), which the library reproduces exactly and which reads as a planted field. As a deliberate
  visual departure, the rows put into the slot stores move each grass piece by a deterministic pseudo-random
  offset (:func:`jitter_piece`) and take the height at the moved point from the same ground callback; the
  library's instances, the counts and the HUD numbers are untouched. The natural layout also turns off the reference
  client's dead spot (no cover at all while the control object's centre cell is the origin cell: |x| < 8 and |y| < 8 m, the square around the
  world origin, where a derived world spawns the player): ``CoverSet(origin_dead_spot=False)``. ``Cover.natural_layout =
  False`` (the ``--grass-layout reference`` flag) draws the documented grid exactly and keeps the dead spot.
* The terrain restarts the cover when it changed (``Terrain.revision``), and only once chunks have been quiet
  for :data:`INVALIDATE_QUIET_S` (or have kept changing for :data:`INVALIDATE_MAX_WAIT_S`), so a stream of
  chunks does not wipe the grass over and over.
"""
from __future__ import annotations

import heapq
import math
import time
from array import array
from typing import Any, Callable, Dict, Iterator, List, Optional, Set, Tuple

from reborn_protocol.link3d.objects import ReplicatorState
from reborn_protocol.link3d.replicate import (CELL, DEFAULT_STEP_BUDGET, MAX_RADIUS, MAX_REPLICAS, MIN_STEP_BUDGET, CoverSet,
                                              split_names)

from . import sanitize
from .collide import shape_key

GRASS_CLASSES = ("DynamicGrassReplicator", "DynamicGrass")
SHAPE_CLASS = "DynamicShapeReplicator"
MAX_REPLICATORS = 32
MAX_COVER_TEXTURES = 8
MAX_NAMES = 8                  # names read from one grass ghost's shapefiles
MAX_SHAPE_NAMES = 32           # names kept from one shape ghost's shapefiles (the rest are cut off the list)
MAX_SHAPE_ROWS = 4096          # shape copies held over all ghosts: the cap of the shape ghosts' own set (nearest cells win)
MAX_REPLICA_SHAPES = 8         # distinct shape files the replicators may name over ALL ghosts, first come (like MAX_COVER_TEXTURES)
MAX_SHAPE_SCALE = 64.0         # a copy's scale on any axis is clamped to this magnitude (the wire allows 1e6)
UNUSABLE_SHAPE = "_"           # stands in for a shape name that must not be asked for (keeps list positions)
SHAPEFILES_MAX = 1024          # characters of shapefiles kept
STEP_BUDGET = DEFAULT_STEP_BUDGET   # placement units per frame while filling (a new ghost, new terrain, a jump)
STEADY_BUDGET = MIN_STEP_BUDGET     # ... and after a step that finished with work to spare (a standing or slowly walking player)
MAX_PIECE_SCALE = 16.0         # a piece's x or y scale, clamped (the wire allows 1e6)
INVALIDATE_QUIET_S = 0.25      # terrain restarts the cover once no chunk changed for this long ...
INVALIDATE_MAX_WAIT_S = 2.0    # ... or after changes kept coming for this long
#: Floats per instance in the rows a :class:`SlotStore` holds: x, y, z, scale x, scale y, yaw, fade end.
ROW = 7
#: Rows per chunk of a slot store: a cell's pieces take whole chunks, so at most CHUNK - 1 padding rows per cell.
#: One row (no tail padding) since 2026-12-04: at 8 every cell's tail was drawn as zero-scale instances, 10 % to 78 %
#: more instances than pieces by the cell's count (9 a cell: 1521 pieces drew 2704 instances).
CHUNK = 1
CHUNK_FLOATS = CHUNK * ROW
MIN_CHUNKS = 512
_PAD_ROW = (0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 1.0)      # zero scale: draws nothing, no division by zero in the shader
_PAD_CHUNK = array("f", _PAD_ROW * CHUNK)

#: Most a piece moves in x or y under the natural layout, metres: half the spacing of the cell's sub-grid, but under this
#: (found by picture: enough to break the rows without pieces clumping into their neighbours).
MAX_JITTER = 0.45

Ground = Callable[[float, float], Optional[Tuple[float, float]]]
CellKey = Tuple[int, int, int]                       # ghost index, cell x, cell y


def terrain_ground(terrain: Any) -> Ground:
    """``ground(x, y) -> (z, normal_z)`` for the terrain model: the same bilinear surface the walker stands on
    (:func:`pyreborn3d.controls.sample_terrain`) with the normal of the square's own surface. ``None`` off the
    256 x 256 grid, in a hole, or where a chunk it needs has not arrived."""
    sq = float(getattr(terrain, "square_size", 0) or 0)
    if sq <= 0 or not getattr(terrain, "chunks", None):
        return lambda x, y: None
    ox, oy = terrain.origin
    height, is_hole = terrain.height, terrain.is_hole
    last = 255.0

    def ground(x: float, y: float) -> Optional[Tuple[float, float]]:
        gx, gy = (x - ox) / sq, (y - oy) / sq
        if not (0.0 <= gx <= last and 0.0 <= gy <= last):
            return None
        sx, sy = min(int(gx), 254), min(int(gy), 254)
        hole = is_hole(sx, sy)
        if hole is None or hole:
            return None
        h00, h10, h01, h11 = height(sx, sy), height(sx + 1, sy), height(sx, sy + 1), height(sx + 1, sy + 1)
        if h00 is None or h10 is None or h01 is None or h11 is None:
            return None
        tx, ty = gx - sx, gy - sy
        z = (h00 * (1 - tx) + h10 * tx) * (1 - ty) + (h01 * (1 - tx) + h11 * tx) * ty
        dzdx = ((h10 - h00) * (1 - ty) + (h11 - h01) * ty) / sq
        dzdy = ((h01 - h00) * (1 - tx) + (h11 - h10) * tx) / sq
        return z, 1.0 / math.sqrt(1.0 + dzdx * dzdx + dzdy * dzdy)
    return ground


def _mix(h: int) -> int:
    """A 32-bit integer finaliser (murmur3's), so close inputs give unrelated outputs."""
    h &= 0xFFFFFFFF
    h ^= h >> 16
    h = (h * 0x85EBCA6B) & 0xFFFFFFFF
    h ^= h >> 13
    h = (h * 0xC2B2AE35) & 0xFFFFFFFF
    return h ^ (h >> 16)


def jitter_piece(ground: Ground, seed: int, cx: int, cy: int, k: int, count: int,
                 x: float, y: float, z: float, lift: float) -> Tuple[float, float, float]:
    """The natural-layout point of piece ``k`` of ``count`` in cell (cx, cy) whose library point is (x, y, z).

    The offset is a hash of the replicator seed, the cell and the piece index (stable across rebuilds, no global
    random state, nothing per frame), up to :data:`MAX_JITTER` and up to half the spacing of the cell's sub-grid
    (the library's ``cols = min(16, floor(sqrt(count)))``). The height follows the ground at the moved point plus
    ``lift``, the piece's height above the ground (the replicator's z offset and the library's lift, the same for
    every piece of a replicator). A point where the ground answers ``None`` (a hole, off the grid) keeps the
    library's point."""
    cols = max(1, min(16, int(math.sqrt(max(1, count)))))
    amp = min(0.5 * CELL / cols, MAX_JITTER)
    h = _mix((seed * 0x9E3779B1) ^ _mix((cx * 0x85EBCA6B) ^ _mix((cy * 0xC2B2AE35) ^ _mix(k * 0x27D4EB2F + 1))))
    nx = x + ((h & 0xFFFF) / 32767.5 - 1.0) * amp
    ny = y + ((_mix(h ^ 0x68E31DA4) & 0xFFFF) / 32767.5 - 1.0) * amp
    new = ground(nx, ny)
    if new is None or not math.isfinite(new[0]):
        return x, y, z
    return nx, ny, new[0] + lift


def _names(state: ReplicatorState) -> List[str]:
    """The texture names of a grass ghost: at most :data:`MAX_NAMES`, the list positions kept (a piece's
    material is an index into the full list), an unusable name as ``""``."""
    out = []
    for raw in split_names(state.shape_files)[:MAX_NAMES]:
        out.append(raw if sanitize.usable_asset_name(raw) and sanitize.image_key(raw) else "")
    return out


def _shape_list(state: ReplicatorState) -> List[str]:
    """The shape names of a shape ghost: at most :data:`MAX_SHAPE_NAMES`, list positions kept (a copy's shape is
    an index into the list), an unusable name as :data:`UNUSABLE_SHAPE`."""
    return [raw if sanitize.usable_asset_name(raw) else UNUSABLE_SHAPE
            for raw in split_names(state.shape_files)[:MAX_SHAPE_NAMES]]


def _finite(v: float, default: float = 0.0) -> float:
    return v if isinstance(v, (int, float)) and math.isfinite(v) else default


def shape_row(inst: Any) -> Optional[Tuple[Any, ...]]:
    """One library shape copy as the row the renderer draws: ``(name, x, y, z, turn x, y, z in degrees,
    scale x, y, z)``. A position that is not finite is refused (None). A turn that is not finite is 0. A scale
    with a non-finite axis becomes (0, 0, 0), which means unit scale; otherwise each axis is clamped to
    :data:`MAX_SHAPE_SCALE` in magnitude."""
    x, y, z = inst.x, inst.y, inst.z
    if not (isinstance(inst.shape, str) and all(isinstance(v, (int, float)) and math.isfinite(v) for v in (x, y, z))):
        return None
    turn = tuple(_finite(v) for v in inst.rotate)
    sc = tuple(inst.scale)
    if not all(isinstance(v, (int, float)) and math.isfinite(v) for v in sc):
        sc = (0.0, 0.0, 0.0)
    sc = tuple(max(-MAX_SHAPE_SCALE, min(MAX_SHAPE_SCALE, float(v))) for v in sc)
    return (inst.shape, float(x), float(y), float(z), *turn, *sc)


class SlotStore:
    """The rows of one texture slot: ``data`` is ``capacity`` chunks of :data:`CHUNK` rows, the free chunks and the
    tails of cells hold padding rows. ``dirty`` names the chunks changed since the renderer last wrote them;
    ``resized`` says the renderer must write everything (it grew, or nothing was written yet). Draw
    ``high * CHUNK`` rows: chunks from ``high`` on are all free."""

    def __init__(self) -> None:
        self.data = array("f")
        self.capacity = 0                                   # chunks
        self.high = 0                                       # chunks below this index may hold rows
        self.used = 0                                       # real rows
        self.cells: Dict[CellKey, Tuple[List[int], int]] = {}
        self.dirty: Set[int] = set()
        self.resized = True
        self._free: List[int] = []                          # heap, lowest chunk first; may hold stale entries
        self._free_set: Set[int] = set()

    def _grow(self, chunks: int) -> None:
        cap = max(MIN_CHUNKS, self.capacity)
        while cap < chunks:
            cap *= 2
        if cap != self.capacity:
            self.data.extend(_PAD_CHUNK * (cap - self.capacity))
            self.capacity = cap
            self.resized = True

    def _alloc(self) -> int:
        while self._free:
            c = heapq.heappop(self._free)
            if c in self._free_set:
                self._free_set.discard(c)
                return c
        c = self.high
        self.high += 1
        self._grow(self.high)
        return c

    def _release(self, c: int) -> None:
        self._release_many([c])

    def _release_many(self, chunks: List[int]) -> None:
        """Free chunks: padding rows written (one write per run of neighbours), marked dirty, put on the free list.
        Nothing is held when ``high`` falls to 0, so the free list is cleared then; a list that is mostly stale
        entries is rebuilt from the live ones."""
        run = sorted(chunks)
        i = 0
        while i < len(run):
            j = i
            while j + 1 < len(run) and run[j + 1] == run[j] + 1:
                j += 1
            self.data[run[i] * CHUNK_FLOATS:(run[j] + 1) * CHUNK_FLOATS] = _PAD_CHUNK * (j - i + 1)
            i = j + 1
        self.dirty.update(run)
        self._free_set.update(run)
        if len(run) > 32:
            self._free.extend(run)
            heapq.heapify(self._free)
        else:
            for c in run:
                heapq.heappush(self._free, c)
        while self.high and (self.high - 1) in self._free_set:
            self.high -= 1
            self._free_set.discard(self.high)
        if not self.high:                                    # nothing is held: no chunk below is free-listed any more
            self._free.clear()
            self._free_set.clear()
        elif len(self._free) > 4 * len(self._free_set) + 256:
            self._free = list(self._free_set)
            heapq.heapify(self._free)

    def put(self, key: CellKey, rows: "array[float]") -> None:
        """Set the rows of one cell (a flat array, :data:`ROW` floats per instance); none drops the cell."""
        n = len(rows) // ROW
        if n == 0:
            self.drop(key)
            return
        chunks, old = self.cells.get(key, ([], 0))
        need = (n + CHUNK - 1) // CHUNK
        while len(chunks) > need:
            self._release(chunks.pop())
        while len(chunks) < need:
            chunks.append(self._alloc())
        for i, c in enumerate(chunks):
            seg = rows[i * CHUNK_FLOATS:(i + 1) * CHUNK_FLOATS]
            if len(seg) < CHUNK_FLOATS:
                seg = seg + _PAD_CHUNK[len(seg):]
            self.data[c * CHUNK_FLOATS:(c + 1) * CHUNK_FLOATS] = seg
            self.dirty.add(c)
        self.cells[key] = (chunks, n)
        self.used += n - old

    def drop(self, key: CellKey) -> None:
        entry = self.cells.pop(key, None)
        if entry is not None:
            self._release_many(entry[0])
            self.used -= entry[1]

    def clear(self) -> None:
        for key in list(self.cells):
            self.drop(key)

    def rows(self) -> Iterator[Tuple[float, ...]]:
        """Every real row (the padding is skipped), in no particular order."""
        for chunks, n in self.cells.values():
            left = n
            for c in chunks:
                for r in range(min(CHUNK, left)):
                    base = c * CHUNK_FLOATS + r * ROW
                    yield tuple(self.data[base:base + ROW])
                left -= CHUNK


class Cover:
    """The cover of one world: accepted replicator ghosts, their placement, the per-texture slot stores."""

    def __init__(self, max_instances: int = MAX_REPLICAS) -> None:
        self._max_instances = max_instances
        self._natural = True
        self._set = CoverSet(max_instances, origin_dead_spot=False)                          # grass
        self._shape_set = CoverSet(MAX_SHAPE_ROWS, origin_dead_spot=False, displace_far=True)   # shape copies
        self._shape_rev = -1
        self._turn = 0                                # which kind steps when the budget fits only one
        self._grass_done = self._shapes_done = True    # the last step of each kind finished or waits at its cap
        self._shape_admitted: Dict[str, None] = {}    # shape key -> None: the names the replicators may ask for
        self.shape_names_refused = 0                  # distinct names over the cap now (not asked for)
        self._near_key: Optional[Tuple[Any, ...]] = None    # nearest_shapes cache
        self._near_rows: List[Tuple[Any, ...]] = []
        self._reps: Dict[int, Tuple[str, ReplicatorState, List[str]]] = {}
        self._live: set = set()                       # ghosts currently in the set (their texture is loaded)
        self._slot_of_key: Dict[str, int] = {}        # texture key -> slot, stable while any ghost names it
        self._slot_name: Dict[int, str] = {}          # slot -> a name the server gave (what gpu.texture takes)
        self._slots_of: Dict[int, List[int]] = {}     # ghost -> slot per name (-1: unusable or over the cap)
        self._shape_cells: Dict[int, Dict[Tuple[int, int], Tuple[Tuple[Any, ...], ...]]] = {}   # ghost -> cell -> copies
        self._shape_held = 0                          # copies over all ghosts
        self._shape_loaded: Callable[[str], bool] = lambda name: False   # what the step in progress asks of a shape name
        self.shape_revision = 0                       # bumped whenever a shape copy was added or dropped
        self._shape_all: Optional[List[Tuple[Any, ...]]] = None          # every copy, rebuilt after a change
        self.slots: Dict[int, SlotStore] = {}         # slot -> its rows
        self._cursor: Dict[int, Tuple[int, Tuple[int, ...]]] = {}     # ghost -> (set revision read, its slots)
        self._ghost_cells: Dict[int, Dict[Tuple[int, int], Tuple[int, ...]]] = {}   # ghost -> cell -> slots used
        self._set_rev = -1
        self._filling = True                          # the last step ran out of budget (full step budget next)
        self._ground: Ground = lambda x, y: None      # the ground of the step in progress
        self._force = False                           # a slot assignment changed: read every ghost again
        self.revision = 0                             # bumped whenever any slot store changed
        self.rejected = 0                             # ghosts refused for the cap (cumulative)
        self.bad_ghosts = 0                           # ghosts dropped because their rows could not be built
        self._terrain_rev = -1                        # the terrain revision the set was last restarted for
        self._seen_rev = -1                           # the latest terrain revision seen
        self._seen_at = 0.0                           # when ``_seen_rev`` was first seen
        self._pending_since = 0.0                     # when the first unapplied terrain change was seen
        # stats for the HUD and the tests
        self.last_work = 0
        self.last_step_s = 0.0
        self.max_step_s = 0.0
        self.last_apply_s = 0.0
        self.max_apply_s = 0.0
        self.cells_applied = 0
        self.restarts = 0

    @property
    def natural_layout(self) -> bool:
        """True (default): jittered pieces and cover in the origin cell; False: the reference's exact grid and its dead spot."""
        return self._natural

    @natural_layout.setter
    def natural_layout(self, value: bool) -> None:
        value = bool(value)
        if value == self._natural:
            return
        self._natural = value
        for index in list(self._live):                    # the set is rebuilt: its ghosts re-enter on the next step
            self._leave_set(index)
        self._set = CoverSet(self._max_instances, origin_dead_spot=not value)
        self._shape_set = CoverSet(MAX_SHAPE_ROWS, origin_dead_spot=not value, displace_far=True)
        self._set_rev = self._shape_rev = -1
        self._filling = True

    # -- the ghosts -----------------------------------------------------------

    def update(self, index: int, class_name: str, state: ReplicatorState) -> bool:
        """Take a replicator ghost (new or changed). False when it was refused (another class, or the cap)."""
        held = self._reps.get(index)
        if held is not None and (held[0] != class_name or (class_name not in GRASS_CLASSES and class_name != SHAPE_CLASS)):
            self.remove(index)                          # the index holds another class now: the old entry goes first
            held = None
        if class_name not in GRASS_CLASSES and class_name != SHAPE_CLASS:
            return False
        if held is None and len(self._reps) >= MAX_REPLICATORS:
            self.rejected += 1
            return False
        copy = state.copy()
        copy.shape_files = sanitize.clean_text(copy.shape_files, SHAPEFILES_MAX)
        if class_name == SHAPE_CLASS:
            copy.shape_files = ",".join(_shape_list(copy))      # the list the placer reads: capped, no bad names
            names: List[str] = []                               # a shape file is not a texture request
        else:
            names = _names(copy)
        self._reps[index] = (class_name, copy, names)
        self._assign_slots()
        if index in self._live:
            self._set_of(class_name).update(index, class_name, copy,
                                            self._shape_ready if class_name == SHAPE_CLASS else None)
            # a changed placement field restarts its cells
            self._filling = True
        return True

    def remove(self, index: int) -> None:
        if self._reps.pop(index, None) is None:
            return
        self._leave_set(index)
        self._assign_slots()

    def _leave_set(self, index: int) -> None:
        """Take a ghost out of the set and its rows out of the stores."""
        if index in self._live:
            self._set.remove(index)
            self._shape_set.remove(index)
            self._live.discard(index)
        self._drop_ghost_cells(index)
        self._cursor.pop(index, None)

    def _set_of(self, class_name: str) -> CoverSet:
        return self._shape_set if class_name == SHAPE_CLASS else self._set

    @staticmethod
    def _shape_name_key(name: str) -> str:
        return name.strip().lower()

    def _shape_ready(self, name: str) -> bool:
        """The placer's ``loaded`` for a shape ghost: the name is one we ask for (usable and within the
        :data:`MAX_REPLICA_SHAPES` admitted names) and the renderer holds the shape. A name that is not admitted is
        never looked up, so it cannot be requested from the server or crowd the renderer's shape store."""
        return (name != UNUSABLE_SHAPE and self._shape_name_key(name) in self._shape_admitted
                and bool(self._shape_loaded(name)))

    @property
    def shape_keys(self) -> Set[str]:
        """The shape file keys the replicators may use now (the renderer keeps them out of its object-shape LRU)."""
        return set(self._shape_admitted)

    def _admit_shape_names(self) -> None:
        """First come, first kept: a name stays admitted while any shape ghost lists it; at most
        :data:`MAX_REPLICA_SHAPES` distinct names, the rest are counted in ``shape_names_refused``. Only a name the
        renderer could load counts (:func:`pyreborn3d.collide.shape_key`: a shape file extension, a plain file name):
        a name that can never load is refused at once, so it cannot hold one of the places."""
        wanted: Dict[str, None] = {}
        refused: Set[str] = set()                    # names that can never load
        for index in sorted(self._reps):
            cls, state, _n = self._reps[index]
            if cls == SHAPE_CLASS:
                for name in split_names(state.shape_files):
                    if name != UNUSABLE_SHAPE:
                        wanted.setdefault(self._shape_name_key(name), None)
                        if not shape_key(name):
                            refused.add(self._shape_name_key(name))
        for key in [k for k in self._shape_admitted if k not in wanted]:
            del self._shape_admitted[key]
        for key in wanted:
            if key not in refused and key not in self._shape_admitted and len(self._shape_admitted) < MAX_REPLICA_SHAPES:
                self._shape_admitted[key] = None
        self.shape_names_refused = len(wanted) - len(self._shape_admitted)

    def _drop_ghost_cells(self, index: int) -> None:
        gone = self._shape_cells.pop(index, None)
        if gone:
            self._shape_held -= sum(len(rows) for rows in gone.values())
            self._shape_all = None
            self.shape_revision += 1
        for cell, slots in self._ghost_cells.pop(index, {}).items():
            for slot in slots:
                store = self.slots.get(slot)
                if store is not None:
                    store.drop((index, cell[0], cell[1]))
        self.revision += 1

    def _assign_slots(self) -> None:
        """Give each distinct texture a slot, at most :data:`MAX_COVER_TEXTURES`. A texture keeps its slot while
        any ghost names it; a slot nobody names is released (its store goes)."""
        wanted: Dict[str, str] = {}
        for index in sorted(self._reps):
            for name in self._reps[index][2]:
                key = sanitize.image_key(name) if name else ""
                if key and key not in wanted:
                    wanted[key] = name
        for key in [k for k in self._slot_of_key if k not in wanted]:
            slot = self._slot_of_key.pop(key)
            self._slot_name.pop(slot, None)
            self.slots.pop(slot, None)
            self._force = True
        for key, name in wanted.items():
            if key not in self._slot_of_key and len(self._slot_of_key) < MAX_COVER_TEXTURES:
                slot = next(s for s in range(MAX_COVER_TEXTURES) if s not in self._slot_name)
                self._slot_of_key[key] = slot
                self._slot_name[slot] = name
        per_ghost: Dict[int, List[int]] = {}
        for index in self._reps:
            per_ghost[index] = [self._slot_of_key.get(sanitize.image_key(n) if n else "", -1)
                                for n in self._reps[index][2]]
        if per_ghost != self._slots_of:
            self._force = True
        self._slots_of = per_ghost
        self._admit_shape_names()

    @property
    def slot_names(self) -> List[str]:
        """The names of the textures in use, by slot number."""
        return [self._slot_name[s] for s in sorted(self._slot_name)]

    def name_of(self, slot: int) -> Optional[str]:
        return self._slot_name.get(slot)

    @property
    def wanted_textures(self) -> List[str]:
        """The names to request from the server: the textures of the accepted grass ghosts."""
        return self.slot_names

    @property
    def replicators(self) -> int:
        return len(self._reps)

    @property
    def shape_replicators(self) -> int:
        """Shape replicator ghosts held."""
        return sum(1 for cls, _s, _n in self._reps.values() if cls == SHAPE_CLASS)

    @property
    def shape_copies(self) -> int:
        """Shape copies held for drawing (over all shape ghosts)."""
        return self._shape_held

    def nearest_shapes(self, xy: Tuple[float, float], limit: int, max_distance: float) -> List[Tuple[Any, ...]]:
        """The nearest ``limit`` shape copies within ``max_distance`` of ``xy`` (horizontal distance, a hard cut),
        nearest first, as :func:`shape_row` rows. The work is bounded by :data:`MAX_SHAPE_ROWS`, and the answer is
        kept while ``xy`` stays in the same cell and no copy was added or dropped (it is sorted from the first
        point asked in that cell)."""
        px, py = xy
        if not (math.isfinite(px) and math.isfinite(py)) or limit <= 0:
            return []
        key = (math.floor(px / CELL), math.floor(py / CELL), limit, max_distance, self.shape_revision)
        if key == self._near_key:
            return self._near_rows
        if self._shape_all is None:
            self._shape_all = [row for cells in self._shape_cells.values() for rows in cells.values() for row in rows]
        cut = max_distance * max_distance
        near = [(d2, i) for i, row in enumerate(self._shape_all)
                for d2 in (((row[1] - px) ** 2 + (row[2] - py) ** 2),) if d2 <= cut]
        self._near_rows = [self._shape_all[i] for _d, i in heapq.nsmallest(limit, near)]
        self._near_key = key
        return self._near_rows

    @property
    def instances(self) -> int:
        """Instances the placers hold (drawn or not)."""
        return self._set.total + self._shape_set.total

    @property
    def drawn(self) -> int:
        """Rows in the slot stores."""
        return sum(s.used for s in self.slots.values())

    def rows(self, slot: int) -> List[Tuple[float, ...]]:
        """The real rows of one slot (tests and tools; the renderer reads the stores' arrays)."""
        store = self.slots.get(slot)
        return list(store.rows()) if store is not None else []

    # -- per frame ------------------------------------------------------------

    def _sync_live(self, loaded: Callable[[str], bool]) -> None:
        for index, (cls, state, names) in self._reps.items():
            if cls in GRASS_CLASSES:
                ready = any(loaded(n) for n in names if n)
            else:
                ready = any(self._shape_ready(n) for n in split_names(state.shape_files))
            if ready and index not in self._live:
                self._set_of(cls).update(index, cls, state, self._shape_ready if cls == SHAPE_CLASS else None)
                self._live.add(index)
                self._filling = True
            elif not ready and index in self._live:
                self._leave_set(index)

    def _terrain_restart(self, terrain: Any, now: float) -> None:
        """Restart the cover for changed terrain once the chunks have been quiet (see the module docstring)."""
        rev = getattr(terrain, "revision", 0)
        if rev != self._seen_rev:
            if self._seen_rev == self._terrain_rev:
                self._pending_since = now
            self._seen_rev, self._seen_at = rev, now
        if self._seen_rev != self._terrain_rev and (
                now - self._seen_at >= INVALIDATE_QUIET_S or now - self._pending_since >= INVALIDATE_MAX_WAIT_S):
            self._terrain_rev = self._seen_rev
            self._set.invalidate()
            self._shape_set.invalidate()
            self._filling = True
            self.restarts += 1

    def step(self, control: Tuple[float, float, float], terrain: Any, loaded: Callable[[str], bool],
             now: Optional[float] = None, shape_loaded: Optional[Callable[[str], bool]] = None) -> int:
        """One frame: bring the live ghosts in line with the loaded textures (grass) and shapes (``shape_loaded``,
        else ``loaded``), restart on new terrain, do one bounded placement step shared by both kinds, apply the
        cells that changed to the slot stores and shape cells. Returns the work the step did (library units)."""
        now = time.monotonic() if now is None else now
        self._shape_loaded = shape_loaded if shape_loaded is not None else loaded
        self._sync_live(loaded)
        self._terrain_restart(terrain, now)
        work = 0
        if len(self._set) or len(self._shape_set):
            began = time.perf_counter()
            self._ground = terrain_ground(terrain)
            budget = STEP_BUDGET if self._filling else STEADY_BUDGET
            grass, shapes = len(self._set) > 0, len(self._shape_set) > 0
            if not grass:
                self._grass_done = True                   # nothing of that kind any more: it does not keep the full budget
            if not shapes:
                self._shapes_done = True
            reserve = max(MIN_STEP_BUDGET, budget // 4)
            order = []                                    # (set, its flag name, its budget) in step order
            if grass and shapes:
                if budget < 2 * MIN_STEP_BUDGET:          # the library's minimum step is all the budget: take turns
                    self._turn ^= 1
                    order = [(self._set, "_grass_done") if self._turn == 0 else (self._shape_set, "_shapes_done")]
                elif self._grass_done != self._shapes_done:     # one kind is idle: it steps first on its reserve, the other gets the rest
                    idle = (self._set, "_grass_done") if self._grass_done else (self._shape_set, "_shapes_done")
                    busy = (self._shape_set, "_shapes_done") if self._grass_done else (self._set, "_grass_done")
                    order = [idle, busy]
                else:                                     # both busy or both idle: grass first, shapes keep a reserve
                    order = [(self._set, "_grass_done"), (self._shape_set, "_shapes_done")]
            elif grass:
                order = [(self._set, "_grass_done")]
            elif shapes:
                order = [(self._shape_set, "_shapes_done")]
            for n, (cover_set, flag) in enumerate(order):
                if len(order) == 1:
                    share = budget
                elif n == 0:
                    share = budget - reserve if cover_set is self._set and self._grass_done == self._shapes_done else reserve
                else:
                    share = budget - work
                report = cover_set.step(control, self._ground, share)
                work += report.work
                setattr(self, flag, report.finished or report.capped)
            done = self._grass_done and self._shapes_done
            self._filling = not done                      # out of budget and not capped: keep the full one
            self.last_step_s = time.perf_counter() - began
            self.max_step_s = max(self.max_step_s, self.last_step_s)
        else:
            self.last_step_s = 0.0
        self.last_work = work
        if self._force or self._set.revision != self._set_rev or self._shape_set.revision != self._shape_rev:
            if not (len(self._set) or len(self._shape_set)):
                self._ground = terrain_ground(terrain)
            self._apply()
        return work

    def _apply(self) -> None:
        """Read what each live ghost's placer changed and write it to the stores. One ghost that cannot be read
        is dropped and counted; it does not stop the others or the frame."""
        began = time.perf_counter()
        self._force = False
        for index in list(self._live):
            rep = self._reps.get(index)
            try:
                self._apply_ghost(index, rep)
            except Exception:
                self.bad_ghosts += 1
                self._reps.pop(index, None)
                self._leave_set(index)
                self._assign_slots()
        self._set_rev = self._set.revision
        self._shape_rev = self._shape_set.revision
        self.last_apply_s = time.perf_counter() - began
        self.max_apply_s = max(self.max_apply_s, self.last_apply_s)

    def _apply_ghost(self, index: int, rep: Tuple[str, ReplicatorState, List[str]]) -> None:
        slots = tuple(self._slots_of.get(index, ()))
        cur = self._cursor.get(index)
        since = cur[0] if cur is not None and cur[1] == slots else 0       # new slots: read the ghost afresh
        ch = self._set_of(rep[0]).changed(index, since)
        if rep[0] == SHAPE_CLASS:
            self._apply_shape_ghost(index, ch)
            return
        if ch.full:
            self._drop_ghost_cells(index)
        cells = self._ghost_cells.setdefault(index, {})
        for cell in ch.dropped:
            self._drop_cell(index, cell, cells)
        fade_end = max(1, min(MAX_RADIUS, int(rep[1].radius))) * CELL + CELL / 2.0
        for cell, items in ch.added.items():
            per_slot: Dict[int, "array[float]"] = {}
            count = len(items)
            seed = rep[1].seed
            lift = 0.0
            natural = self.natural_layout and count > 0
            if natural:                                    # the piece height above the ground: one lookup a cell
                first = self._ground(items[0].x, items[0].y)
                natural = first is not None
                lift = items[0].z - first[0] if natural else 0.0
            for k, g in enumerate(items):
                m = g.material
                slot = slots[m] if 0 <= m < len(slots) else -1
                if slot < 0:
                    continue
                buf = per_slot.get(slot)
                if buf is None:
                    buf = per_slot[slot] = array("f")
                x, y, z = g.x, g.y, g.z
                if natural:
                    x, y, z = jitter_piece(self._ground, seed, cell[0], cell[1], k, count, x, y, z, lift)
                buf.extend((x, y, z, min(g.scale_x, MAX_PIECE_SCALE), min(g.scale_y, MAX_PIECE_SCALE),
                            g.yaw, fade_end))
            for slot in cells.get(cell, ()):
                if slot not in per_slot and slot in self.slots:
                    self.slots[slot].drop((index, cell[0], cell[1]))
            for slot, buf in per_slot.items():
                store = self.slots.get(slot)
                if store is None:
                    store = self.slots[slot] = SlotStore()
                store.put((index, cell[0], cell[1]), buf)
            if per_slot:
                cells[cell] = tuple(per_slot)
            else:
                cells.pop(cell, None)
            self.cells_applied += 1
        if ch.added or ch.dropped or ch.full:
            self.revision += 1
        self._cursor[index] = (ch.revision, slots)

    def _apply_shape_ghost(self, index: int, ch: Any) -> None:
        if ch.full:
            self._drop_ghost_cells(index)
        cells = self._shape_cells.setdefault(index, {})
        for cell in ch.dropped:
            old = cells.pop(cell, None)
            if old is not None:
                self._shape_held -= len(old)
        for cell, items in ch.added.items():
            old = cells.pop(cell, None)
            if old is not None:
                self._shape_held -= len(old)
            rows = tuple(r for r in map(shape_row, items) if r is not None)
            if not rows:
                continue
            cells[cell] = rows
            self._shape_held += len(rows)
            self.cells_applied += 1
        if ch.added or ch.dropped or ch.full:
            self._shape_all = None
            self.shape_revision += 1
            self.revision += 1
        self._cursor[index] = (ch.revision, ())

    def _drop_cell(self, index: int, cell: Tuple[int, int], cells: Dict[Tuple[int, int], Tuple[int, ...]]) -> None:
        for slot in cells.pop(cell, ()):
            store = self.slots.get(slot)
            if store is not None:
                store.drop((index, cell[0], cell[1]))
        self.cells_applied += 1

    def hud_line(self) -> str:
        """One line for the HUD: how much cover there is and what the last step cost."""
        shapes = self.shape_replicators
        return "cover %d pieces (%d drawn) in %d grass ghosts%s   step %d units %.2f ms" % (
            self.instances, self.drawn + self._shape_held, self.replicators - shapes,
            ", %d shape ghosts (%d copies)" % (shapes, self._shape_held) if shapes else "", self.last_work,
            self.last_step_s * 1000.0)
