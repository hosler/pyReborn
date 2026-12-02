"""Where the own walker may stand among the scene's shapes, pure logic (no numpy, no GL).

The client predicts what the server will refuse, so a wall stops the character where it stands
instead of the server pulling it back. What the link gives the client is all it uses: the ghosted
GameObjects (shape, transform, scale, flags) and the bounds of the shapes it downloaded for
drawing. The rules, and what is chosen where nothing is documented:

* The body is a square footprint, axis aligned, of half side :data:`BODY_HALF_HEIGHTS` character
  heights. With a person 1.8 m tall that is the 2D player's collision box, 2 x 2 tiles round the
  standing point (pygserver ``world3d/bridge.py``, ``Player::getCollisionBoundingBox``), and one
  world unit is one tile, so a derived world's shapes stop the body where the 2D tiles stop the
  2D body.
* An obstacle is a GameObject with the collision flag (section 13 bit 0x40) whose shape has been
  loaded; never the own object, an object that moves (a movetype, or a position that changed since it
  was first seen), one that wears the own object's shape (players all do) or one named like a relayed
  player (``Player_``, pygserver ``world3d.Session3D.scene_object``). The link carries no player role:
  a GameObject is a GameObject, and the player flags (solid, collision) are the scene objects' too. Its footprint is its shape's bounding box under the object's
  transform, seen from above, when that box reaches from below :data:`BODY_TOP_HEIGHTS` to above
  :data:`STEP_HEIGHTS` over the object's base: a flat door pad is stepped over, a thing hanging
  higher than a head is walked under. The lab saw no client-side collision with shapes
  in the 5.12 client (third-party/Graal_analysis/torque/3d-capability-board.tsv, T3D-074); this is
  a prediction of the server's refusal, not a copy of that client.
* Terrain: a square steeper than :data:`SLOPE_LIMIT` (rise per metre) is a wall (:func:`cliff_under`).
* All of this is prediction, switched by the play loop (``Play(collision=...)``): the 5.12 client does none,
  so by default (``auto``) it starts only after the server has refused a step.
* :meth:`Obstacles.slide` moves the body x first, then y, each part stopping flush against what it
  hits: the axis-separated slide the server's tile collision uses (pygserver ``Bridge.collide``),
  so a diagonal push along a wall slides where the server slides. A body that already overlaps something
  is not held at all: the server places a blocked mover itself (pygserver ``Bridge.free_spot``), and the
  prediction only resumes once the body is free (this also lets it out of a spot the client over-blocks).

Objects and their footprints are bounded: only objects within the near radius are placed (at most
MAX_PLACED), and a footprint that would cover too many grid cells is kept in a short list tested
every time.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple

Vec2 = Tuple[float, float]
Vec3 = Tuple[float, float, float]
Bounds = Tuple[Vec3, Vec3]
Box = Tuple[float, float, float, float]

#: The body: half side of its square footprint, and the band of an obstacle's height that is solid,
#: in character heights (module docstring).
BODY_HALF_HEIGHTS = 1.0 / 1.8
STEP_HEIGHTS = 0.2
BODY_TOP_HEIGHTS = 1.0
#: Objects within this many character heights of the walker are placed (and kept until 1.5 times it).
NEAR_HEIGHTS = 40.0
#: Steepest walkable ground, metres of rise per metre (about 56 degrees): a stock hill on 8 m squares stays far
#: below it, pygserver's derived rock (2.5 m over one metre) far above (:func:`cliff_under`).
SLOPE_LIMIT = 1.5
#: Halvings that find the contact after the last free sample of a slide part.
CONTACT_ITERATIONS = 6
MAX_PLACED = 512
MAX_CELLS_PER_PIECE = 256
FLAG_COLLISION = 0x40
PLAYER_NAME_PREFIX = "player_"
SHAPE_EXTENSIONS = (".3ds", ".dts")
_EPS = 1e-4                   # touching (to a tenth of a millimetre) is not overlapping: float32 boxes on tile edges


def shape_key(name: Any) -> str:
    """The lower-cased plain file name a shape is kept under ('' when it is no shape file name)."""
    if not isinstance(name, str):
        return ""
    key = name.strip().lower()
    if not key.endswith(SHAPE_EXTENSIONS) or "/" in key or "\\" in key or ".." in key or len(key) > 128:
        return ""
    return key


def shape_bounds(shape: Any) -> Optional[Bounds]:
    """The (min, max) corners of a loaded shape's bounding box in shape units (``content.three_ds.Shape3D``
    ``bounds_min``/``bounds_max``), None when it has no usable box."""
    try:
        lo = tuple(float(v) for v in shape.bounds_min)
        hi = tuple(float(v) for v in shape.bounds_max)
    except (AttributeError, TypeError, ValueError):
        return None
    if len(lo) != 3 or len(hi) != 3 or not all(math.isfinite(v) for v in lo + hi):
        return None
    if any(a > b for a, b in zip(lo, hi)) or getattr(shape, "empty", False):
        return None
    return lo, hi  # type: ignore[return-value]


def _rotation(axis: Sequence[float], angle: float) -> Tuple[Tuple[float, float, float], ...]:
    """3x3 rotation for the engine's convention (positive about +z is clockwise from above); the same as
    ``render.space.axis_angle_matrix``, without numpy."""
    n = math.sqrt(sum(c * c for c in axis))
    if n < 1e-9 or angle == 0.0:
        return ((1.0, 0.0, 0.0), (0.0, 1.0, 0.0), (0.0, 0.0, 1.0))
    x, y, z = (c / n for c in axis)
    c, s = math.cos(-angle), math.sin(-angle)
    t = 1.0 - c
    return ((t * x * x + c, t * x * y - s * z, t * x * z + s * y),
            (t * x * y + s * z, t * y * y + c, t * y * z - s * x),
            (t * x * z - s * y, t * y * z + s * x, t * z * z + c))


def _hull(points: Sequence[Vec2]) -> List[Vec2]:
    """Convex hull, counter-clockwise (monotone chain); a degenerate set gives its extreme points."""
    pts = sorted(set(points))
    if len(pts) <= 2:
        return pts

    def cross(o: Vec2, a: Vec2, b: Vec2) -> float:
        return (a[0] - o[0]) * (b[1] - o[1]) - (a[1] - o[1]) * (b[0] - o[0])
    lower: List[Vec2] = []
    for p in pts:
        while len(lower) >= 2 and cross(lower[-2], lower[-1], p) <= 0:
            lower.pop()
        lower.append(p)
    upper: List[Vec2] = []
    for p in reversed(pts):
        while len(upper) >= 2 and cross(upper[-2], upper[-1], p) <= 0:
            upper.pop()
        upper.append(p)
    return lower[:-1] + upper[:-1]


@dataclass
class Piece:
    """One convex piece of an obstacle's footprint: its outline, bounds and separating axes."""

    points: Tuple[Vec2, ...]
    box: Tuple[float, float, float, float]
    axes: Tuple[Vec2, ...]

    @classmethod
    def of(cls, points: Sequence[Vec2]) -> "Piece":
        xs, ys = [p[0] for p in points], [p[1] for p in points]
        axes: List[Vec2] = []
        for i, p in enumerate(points):
            q = points[(i + 1) % len(points)]
            ex, ey = q[0] - p[0], q[1] - p[1]
            n = math.hypot(ex, ey)
            if n > 1e-9:
                a = (-ey / n, ex / n)
                if all(abs(a[0] * b[1] - a[1] * b[0]) > 1e-9 for b in axes):
                    axes.append(a)
        return cls(tuple(points), (min(xs), min(ys), max(xs), max(ys)), tuple(axes))

    def overlaps(self, x0: float, y0: float, x1: float, y1: float) -> bool:
        """True when the piece and the square [x0, x1] x [y0, y1] overlap by more than touching."""
        b = self.box
        if b[2] <= x0 + _EPS or b[0] >= x1 - _EPS or b[3] <= y0 + _EPS or b[1] >= y1 - _EPS:
            return False
        cx, cy, hx, hy = (x0 + x1) / 2.0, (y0 + y1) / 2.0, (x1 - x0) / 2.0, (y1 - y0) / 2.0
        for ax, ay in self.axes:
            c = cx * ax + cy * ay
            r = hx * abs(ax) + hy * abs(ay)
            dots = [p[0] * ax + p[1] * ay for p in self.points]
            if max(dots) <= c - r + _EPS or min(dots) >= c + r - _EPS:
                return False
        return True


@dataclass
class _Placed:
    key: tuple
    pieces: List[Piece]


class Obstacles:
    """The shapes near the walker as footprint pieces in a grid. :meth:`refresh` follows the world;
    :meth:`blocked` and :meth:`slide` answer for a body of half side ``half`` (set by :meth:`refresh`)."""

    def __init__(self, want: Optional[Callable[[str], None]] = None) -> None:
        #: Called with the name of a shape an obstacle needs and that is not here (the app asks its asset
        #: store); the shape comes back through :meth:`add_shape`.
        self.want = want
        self.bounds: Dict[str, Optional[Bounds]] = {}
        self.half = BODY_HALF_HEIGHTS * 1.8
        self._height = 1.8
        self._placed: Dict[int, _Placed] = {}
        self._first_seen: Dict[int, Vec3] = {}   # where each object was first seen; one that moved is a mover
        self._movers: Set[int] = set()
        self._cell = 2.0
        self._grid: Dict[Tuple[int, int], List[Piece]] = {}
        self._wide: List[Piece] = []
        self._dirty = False
        self.missing: Set[str] = set()      # shapes obstacles need that are not loaded

    # -- shapes and objects ----------------------------------------------------

    def add_shape(self, name: str, shape: Any) -> None:
        """A loaded shape (anything with ``bounds_min``/``bounds_max``; None for a file that failed, which
        then never blocks); objects wearing it are placed again."""
        self.add_bounds(name, shape_bounds(shape) if shape is not None else None)

    def add_bounds(self, name: str, bounds: Optional[Bounds]) -> None:
        """A shape's bounding box given directly (tests, tools)."""
        key = shape_key(name)
        if not key:
            return
        self.bounds[key] = bounds
        self.missing.discard(key)
        for index in [i for i, p in self._placed.items() if p.key[0] == key]:
            del self._placed[index]
        self._dirty = True

    def refresh(self, world: Any, centre: Vec3, height: float) -> None:
        """Place the obstacles near ``centre`` for a character ``height`` tall; forget the far and gone ones."""
        if not (math.isfinite(height) and height > 0):
            return
        if height != self._height:
            self._height = height
            self.half = BODY_HALF_HEIGHTS * height
            self._cell = max(2.0 * self.half, 1e-3)
            self._placed.clear()
            self._dirty = True
        own = getattr(world, "control_object", None)
        own_index = getattr(world, "control_index", -1)
        own_shape = shape_key(getattr(own, "shape", "")) if own is not None else ""
        near = NEAR_HEIGHTS * height
        keep = 1.5 * near
        seen: Set[int] = set()
        for index, obj in getattr(world, "objects", {}).items():
            if (index == own_index or getattr(obj, "class_name", "") != "GameObject"
                    or not int(getattr(obj, "flags", 0)) & FLAG_COLLISION or getattr(obj, "movetype", "")
                    or str(getattr(obj, "name", "")).lower().startswith(PLAYER_NAME_PREFIX)):
                continue
            key = shape_key(getattr(obj, "shape", ""))
            if not key or key == own_shape or index in self._movers:
                continue
            pos = obj.position
            first = self._first_seen.setdefault(index, tuple(pos))     # type: ignore[arg-type]
            if tuple(pos) != first:
                self._movers.add(index)              # it moved: a player or a mover, never an obstacle
                continue
            d = math.hypot(pos[0] - centre[0], pos[1] - centre[1])
            placed = self._placed.get(index)
            if d > (keep if placed is not None else near):
                continue
            state = (key, tuple(pos), tuple(obj.axis), obj.angle, tuple(obj.scale))
            seen.add(index)
            if placed is not None and placed.key == state:
                continue
            if key not in self.bounds:
                self.missing.add(key)
                if self.want is not None:
                    self.want(key)
                if placed is not None:
                    del self._placed[index]
                    self._dirty = True
                continue
            if placed is None and len(self._placed) >= MAX_PLACED:
                continue
            self._placed[index] = _Placed(state, self._footprint(self.bounds[key], pos, obj.axis, obj.angle,
                                                                 obj.scale))
            self._dirty = True
        for index in [i for i in self._placed if i not in seen]:
            del self._placed[index]
            self._dirty = True
        live = getattr(world, "objects", {})
        for index in [i for i in self._first_seen if i not in live]:
            del self._first_seen[index]           # a ghost index is reused for a new object
            self._movers.discard(index)
        if self._dirty:
            self._rebuild()

    def _footprint(self, bounds: Optional[Bounds], pos: Vec3, axis: Vec3, angle: float, scale: Vec3) -> List[Piece]:
        if bounds is None:
            return []
        sx, sy, sz = scale
        if sx == 0.0 and sy == 0.0 and sz == 0.0:
            sx = sy = sz = 1.0
        r = _rotation(axis, angle)
        lo, hi = bounds
        corners = []
        for vx in (lo[0], hi[0]):
            for vy in (lo[1], hi[1]):
                for vz in (lo[2], hi[2]):
                    vx_, vy_, vz_ = vx * sx, vy * sy, vz * sz
                    corners.append((r[0][0] * vx_ + r[0][1] * vy_ + r[0][2] * vz_ + pos[0],
                                    r[1][0] * vx_ + r[1][1] * vy_ + r[1][2] * vz_ + pos[1],
                                    r[2][0] * vx_ + r[2][1] * vy_ + r[2][2] * vz_ + pos[2]))
        if (max(c[2] for c in corners) <= pos[2] + STEP_HEIGHTS * self._height
                or min(c[2] for c in corners) >= pos[2] + BODY_TOP_HEIGHTS * self._height):
            return []
        outline = _hull([(c[0], c[1]) for c in corners])
        return [Piece.of(outline)] if outline else []

    def _rebuild(self) -> None:
        self._dirty = False
        self._grid = {}
        self._wide = []
        c = self._cell
        for placed in self._placed.values():
            for piece in placed.pieces:
                b = piece.box
                i0, i1 = int(math.floor(b[0] / c)), int(math.floor(b[2] / c))
                j0, j1 = int(math.floor(b[1] / c)), int(math.floor(b[3] / c))
                if (i1 - i0 + 1) * (j1 - j0 + 1) > MAX_CELLS_PER_PIECE:
                    self._wide.append(piece)
                    continue
                for j in range(j0, j1 + 1):
                    for i in range(i0, i1 + 1):
                        self._grid.setdefault((i, j), []).append(piece)

    @property
    def placed(self) -> int:
        return len(self._placed)

    @property
    def pieces(self) -> int:
        return sum(len(p.pieces) for p in self._placed.values())

    # -- queries ---------------------------------------------------------------

    def blocked(self, x: float, y: float) -> bool:
        """True when the body standing at (x, y) overlaps an obstacle."""
        h = self.half
        x0, y0, x1, y1 = x - h, y - h, x + h, y + h
        c = self._cell
        seen: Set[int] = set()
        for j in range(int(math.floor(y0 / c)), int(math.floor(y1 / c)) + 1):
            for i in range(int(math.floor(x0 / c)), int(math.floor(x1 / c)) + 1):
                for piece in self._grid.get((i, j), ()):
                    if id(piece) in seen:
                        continue
                    seen.add(id(piece))
                    if piece.overlaps(x0, y0, x1, y1):
                        return True
        return any(piece.overlaps(x0, y0, x1, y1) for piece in self._wide)

    def slide(self, start: Vec2, end: Vec2, free: Optional[Callable[[float, float], bool]] = None) -> Vec2:
        """Where a body moving from ``start`` toward ``end`` stops: see :func:`slide`; ``free`` adds a test
        of the caller's (the terrain) to the obstacles."""
        def ok(x: float, y: float) -> bool:
            return not self.blocked(x, y) and (free is None or free(x, y))
        return slide(start, end, ok, max(self.half, 1e-3))


def cliff_under(terrain: Any, x: float, y: float, half: float, slope: float = SLOPE_LIMIT) -> bool:
    """True when a body of half side ``half`` at (x, y) stands over a cliff square: a terrain square that rises
    more than ``slope`` metres per metre between two of its corners (along an edge, or a diagonal over its
    length), whatever the square size. A square whose chunk has not arrived, or past the grid, is no cliff.

    The slope rule: walking ground (a shore, an ordinary hill) is far below SLOPE_LIMIT, and pygserver's derived
    rock (``world3d/derive.py``: every blocking tile no object explains rises 2.5 m within one 1 m square) is
    far above it."""
    return bool(cliff_squares(terrain, x, y, half, slope, first=True))


def cliff_squares(terrain: Any, x: float, y: float, half: float, slope: float = SLOPE_LIMIT,
                  first: bool = False) -> Set[Box]:
    """The bounds of the cliff squares (:func:`cliff_under`) the body overlaps; with ``first``, at most one."""
    out: Set[Box] = set()
    square = getattr(terrain, "square_size", 0) or 0
    if square <= 0 or not getattr(terrain, "chunks", None):
        return out
    ox, oy = terrain.origin
    i0, i1 = int(math.floor((x - half - ox) / square)), int(math.floor((x + half - ox) / square))
    j0, j1 = int(math.floor((y - half - oy) / square)), int(math.floor((y + half - oy) / square))
    for j in range(max(j0, 0), min(j1, 254) + 1):
        for i in range(max(i0, 0), min(i1, 254) + 1):
            # a square the body only touches along an edge does not count
            if (ox + (i + 1) * square <= x - half + _EPS or ox + i * square >= x + half - _EPS
                    or oy + (j + 1) * square <= y - half + _EPS or oy + j * square >= y + half - _EPS):
                continue
            h00, h10, h01, h11 = (terrain.height(i + di, j + dj) for dj in (0, 1) for di in (0, 1))
            if h00 is None or h10 is None or h01 is None or h11 is None:
                continue
            edge = max(abs(h10 - h00), abs(h01 - h00), abs(h11 - h10), abs(h11 - h01)) / square
            diagonal = max(abs(h11 - h00), abs(h10 - h01)) / (square * math.sqrt(2.0))
            if max(edge, diagonal) > slope:
                out.add((ox + i * square, oy + j * square, ox + (i + 1) * square, oy + (j + 1) * square))
                if first:
                    return out
    return out


def slide(start: Vec2, end: Vec2, free: Callable[[float, float], bool], sample: float) -> Vec2:
    """Axis-separated slide: the step's x part from ``start``, then its y part from where that stopped, each
    walked in samples no longer than ``sample`` and stopped flush (CONTACT_ITERATIONS halvings) at the first
    position ``free`` refuses. A body that is not free at ``start`` moves to ``end``: the server, not the
    prediction, decides where a blocked mover goes. The same rule as pygserver ``Bridge.collide``."""
    sx, sy = start
    if not free(sx, sy):
        return end
    x = _reach(lambda c: free(c, sy), sx, end[0], sample)
    y = _reach(lambda c: free(x, c), sy, end[1], sample)
    return (x, y)


def _reach(free: Callable[[float], bool], start: float, end: float, sample: float) -> float:
    d = end - start
    if d == 0.0:
        return start
    n = max(1, int(math.ceil(abs(d) / sample)))
    lo = 0.0
    for i in range(1, n + 1):
        hi = i / n
        if free(start + d * hi):
            lo = hi
            continue
        for _ in range(CONTACT_ITERATIONS):
            mid = (lo + hi) / 2.0
            if free(start + d * mid):
                lo = mid
            else:
                hi = mid
        return start + d * lo
    return end
