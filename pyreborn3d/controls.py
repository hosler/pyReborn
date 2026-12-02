"""Input state and movement for the 3D client, pure logic (no GL, glfw, numpy or pygame).

The app's glfw callbacks only write :class:`InputState`; :meth:`Controller.update` turns one tick of that
input into the own object's next transform and the eye. Everything here is therefore testable without a
window.

What the notes say, and what is chosen where they are silent:

* Who owns the position: the client predicts it and the server's word wins. It holds and reports its own
  control-object position every packet; the real client yields only to an explicit server move, after
  which it ignores its own reports for about two seconds
  (third-party/Graal_analysis/torque/3d-state-authority-420r6-2026-11-25.md, "What the client trusts
  from itself"). Here every server state that is not our own report coming back is taken at once
  (:mod:`pyreborn3d.play`): a short one as a refused step (:meth:`Controller.correct`, then
  :meth:`Controller.refuse` keeps the walk out of that direction), a long one as a move
  (:meth:`Controller.place`). The walk itself collides with the scene (:mod:`pyreborn3d.collide`), so
  a wall rarely needs the server.
* Camera modes: the 5.12 client has no first-person toggle and no camera functions; the camera is driven by
  the server through the ``Camera`` ghost, and a ``Camera`` as control object is simply the eye
  (third-party/Graal_analysis/torque/3d-formats-renderer-camera-by-build.md, "Camera classes"; live-512-third-
  party-session-2026-11-24.md, "A Camera as the control object"). Chasing, orbiting and walking are done by
  scripts there (the community guide's "Walker" example places a free camera 6 behind and 3 above the player,
  looking a little down, and steps 0.25 per 70 ms). Our modes are therefore our own: ``first``, ``third``
  (chase behind the own object) and ``free`` (fly the camera, own object stays). With a Camera as the control
  object the mode is forced to ``free`` and the flight IS the control object's movement.
* The client's field of view comes from the server per packet (default 90, same file) and is not set here.
* Scale: taken from the scene (:func:`world_scale`), not one constant. With a terrain the unit is the metre (the
  terrain's squares are whole metres, link-spec 2.7) and the character is a person, 1.8 m, however large the
  world: a 2048-unit world must not make the walker 41 units tall (pygserver's own limit is 40 m/s, so a scaled-up
  walker would be pulled back every packet). Without a terrain the character is a fiftieth of the extent of the
  objects, which gives 0.4 in the third-party scene (about 20 units across, 0.44-unit character). Walk, run, jump,
  gravity, step height and chase distance follow the height.
* Gravity and terrain following are chosen (the notes say only that the real 5.12 does no local physics that
  anyone observed): the walker stands on the bilinear terrain height; a hole has no floor; a missing chunk
  holds the height (no falling into the unknown); with no terrain at all the walker stays on a flat plane and
  Space/Ctrl move it up and down.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, FrozenSet, Iterable, NamedTuple, Optional, Sequence, Tuple

from .chat import ChatEntry
from .collide import BODY_HALF_HEIGHTS, cliff_under, slide

Vec3 = Tuple[float, float, float]

MODE_FIRST = "first"
MODE_THIRD = "third"
MODE_FREE = "free"
MODES = (MODE_FIRST, MODE_THIRD, MODE_FREE)

#: The character is this share of the scene extent tall, within [MIN, MAX] world units.
HEIGHT_PER_EXTENT = 1.0 / 50.0
PERSON_HEIGHT_M = 1.8
MIN_CHARACTER_HEIGHT = 0.05
MAX_CHARACTER_HEIGHT = 50.0
#: Speeds in character heights per second.
WALK_HEIGHTS_PER_S = 4.0
RUN_FACTOR = 2.5
FLY_HEIGHTS_PER_S = 6.0
BOOST_FACTOR = 4.0
GRAVITY_HEIGHTS_PER_S2 = 12.0
JUMP_HEIGHTS = 0.6            # apex of a jump
STEP_UP_HEIGHTS = 0.8         # a rise steeper than this blocks the walk (a wall, not a slope)
STEP_DOWN_HEIGHTS = 0.6       # a drop larger than this makes the walker fall instead of snap
EYE_HEIGHTS = 0.9             # eye above the feet
CHASE_HEIGHTS = 4.5           # third-person default distance behind the head (the zoom starts here)
CAM_MIN_HEIGHTS = 1.5         # closest and farthest the zoom goes, in character heights
CAM_MAX_HEIGHTS = 12.0
ZOOM_STEP = 1.15              # one zoom step multiplies the distance by this
MAX_ZOOM_STEPS = 50.0
FOLLOW_OMEGA = 10.0           # follow lag: critically damped, settles in about 4 / omega seconds
FOLLOW_SNAP_HEIGHTS = 6.0     # the camera target this far from the character snaps instead of gliding
FACING_TURN_RATE = 8.0        # radians per second the character turns toward its direction of travel
LINE_SAMPLES = 10             # samples along the head-to-eye line that look for terrain in the way
CHASE_CLEARANCE_HEIGHTS = 0.3
FALL_LIMIT_HEIGHTS = 200.0    # falling this far below the last solid ground puts the walker back on it
TURN_RATE = 2.0               # radians per second for the turn keys
MAX_DT = 0.1
PITCH_LIMIT = math.radians(89.0)
THIRD_PERSON_PITCH = math.radians(-20.0)    # looks down enough to see the ground and the top of the character
THIRD_PITCH_MIN = math.radians(-80.0)
THIRD_PITCH_MAX = math.radians(35.0)
MIN_EXTENT = 1.0
MAX_EXTENT = MAX_CHARACTER_HEIGHT / HEIGHT_PER_EXTENT     # beyond this the height cap applies anyway
MIN_PULL_IN = 0.15            # the camera never comes closer to the head than this share of its distance
EDGE_MARGIN = 0.01            # squares kept inside the terrain edge
#: After the server refused a step (:meth:`Controller.refuse`), the walk keeps out of the refused direction
#: until the input turns more than LATCH_TURN away from what it was, stops, or the walker has gone
#: LATCH_RELEASE_HEIGHTS from where it was put.
LATCH_TURN = math.radians(30.0)
LATCH_RELEASE_HEIGHTS = 2.0
#: A refused step is about one step long: the walk's speed times (the link's round trip + REFUSED_SLACK_S), or
#: REFUSED_STEP_M without a round-trip figure (live back-steps were 0.17 to 0.48 m). A longer correction is a
#: server move (a knockback, a script, a warp): no latch (:meth:`Controller.refused_step_limit`).
REFUSED_SLACK_S = 0.1
REFUSED_STEP_M = 0.75
#: A correction is a refused step only when it pulls the walker back against its walk: the prediction minus the
#: corrected position within this angle of the walk direction. A push sideways or forwards is something else.
REFUSED_ANGLE = math.radians(60.0)


def _num(value: Any, default: float = 0.0) -> float:
    try:
        v = float(value)
    except (TypeError, ValueError, OverflowError):
        return default
    return v if math.isfinite(v) else default


def _axis(value: Any) -> float:
    return max(-1.0, min(1.0, _num(value)))


# -- scale -----------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Scale:
    """Every length the walker uses, derived from one number: the character height."""

    height: float
    walk_speed: float
    run_speed: float
    fly_speed: float
    gravity: float
    jump_speed: float
    step_up: float
    step_down: float
    eye_height: float
    chase_distance: float
    chase_clearance: float
    fall_limit: float


def scale_for(extent: Any) -> Scale:
    """The :class:`Scale` for a scene ``extent`` world units across (a non-finite extent counts as 1)."""
    ext = max(_num(extent, MIN_EXTENT), MIN_EXTENT)
    return scale_for_height(ext * HEIGHT_PER_EXTENT)


def scale_for_height(height: Any) -> Scale:
    """The :class:`Scale` for a character ``height`` world units tall (clamped to a sane range)."""
    h = min(max(_num(height, MIN_CHARACTER_HEIGHT), MIN_CHARACTER_HEIGHT), MAX_CHARACTER_HEIGHT)
    g = GRAVITY_HEIGHTS_PER_S2 * h
    return Scale(height=h, walk_speed=WALK_HEIGHTS_PER_S * h, run_speed=WALK_HEIGHTS_PER_S * RUN_FACTOR * h,
                 fly_speed=FLY_HEIGHTS_PER_S * h, gravity=g, jump_speed=math.sqrt(2.0 * g * JUMP_HEIGHTS * h),
                 step_up=STEP_UP_HEIGHTS * h, step_down=STEP_DOWN_HEIGHTS * h, eye_height=EYE_HEIGHTS * h,
                 chase_distance=CHASE_HEIGHTS * h, chase_clearance=CHASE_CLEARANCE_HEIGHTS * h,
                 fall_limit=FALL_LIMIT_HEIGHTS * h)


def world_scale(world: Any, exclude: Optional[int] = None) -> Scale:
    """The scale for a world: a person (1.8 m) when it has a terrain measured in metres, else from its objects
    (``exclude`` is the own object's index, which does not count)."""
    if _num(getattr(getattr(world, "terrain", None), "square_size", 0)) > 0:
        return scale_for_height(PERSON_HEIGHT_M)
    return scale_for(world_extent(world, exclude))


def _median(values: list) -> float:
    v = sorted(values)
    n = len(v)
    return v[n // 2] if n % 2 else 0.5 * (v[n // 2 - 1] + v[n // 2])


def world_extent(world: Any, exclude: Optional[int] = None) -> float:
    """How many world units across the scene is: twice the median distance of its objects from their median
    centre, within [MIN_EXTENT, MAX_EXTENT]. The median keeps one far-away object from stretching the scene; the
    own object (``exclude``) is left out so walking never changes it."""
    pts = [o.position for i, o in getattr(world, "objects", {}).items()
           if i != exclude and getattr(o, "class_name", "") in ("GameObject", "Camera")]
    pts = [p for p in pts if all(math.isfinite(c) for c in p)]
    if not pts:
        return MIN_EXTENT
    centre = tuple(_median([p[i] for p in pts]) for i in range(3))
    radius = _median([math.dist(p, centre) for p in pts])
    return min(max(2.0 * radius, MIN_EXTENT), MAX_EXTENT)


class ScaleLatch:
    """The scale of an object-only scene, held steady once the scene has settled.

    A measure is taken at each :meth:`update` (the caller paces them). The first scale is latched when two
    consecutive measures agree within ``SETTLE_RATIO``; after that it changes only when the measure stays more
    than ``CHANGE_RATIO`` away from the latched one for ``CHANGE_COUNT`` updates in a row.
    """

    SETTLE_RATIO = 1.25
    CHANGE_RATIO = 4.0
    CHANGE_COUNT = 3

    def __init__(self) -> None:
        self.extent: Optional[float] = None
        self.scale: Optional[Scale] = None
        self._last = 0.0
        self._off = 0

    def update(self, world: Any, exclude: Optional[int] = None) -> Scale:
        if _num(getattr(getattr(world, "terrain", None), "square_size", 0)) > 0:
            self.scale = scale_for_height(PERSON_HEIGHT_M)
            return self.scale
        now = world_extent(world, exclude)
        if self.extent is None:
            if self._last > 0 and max(now, self._last) <= self.SETTLE_RATIO * min(now, self._last):
                self.extent = now
            self.scale = scale_for(now)
            self._last = now
            return self.scale
        if max(now, self.extent) > self.CHANGE_RATIO * min(now, self.extent):
            self._off += 1
            if self._off >= self.CHANGE_COUNT:
                self.extent, self._off = now, 0
                self.scale = scale_for(now)
        else:
            self._off = 0
        return self.scale  # type: ignore[return-value]


# -- terrain ---------------------------------------------------------------------------------------------------

OK, HOLE, MISSING, OUTSIDE, NONE = "ok", "hole", "missing", "outside", "none"


class TerrainSample(NamedTuple):
    height: Optional[float]
    status: str


def sample_terrain(terrain: Any, x: Any, y: Any) -> TerrainSample:
    """Height of the terrain at world ``(x, y)`` by bilinear interpolation between the four square corners.

    Status ``ok`` carries a height. ``hole``: the square is a hole (no floor). ``missing``: a chunk the sample
    needs has not arrived. ``outside``: beyond the 256 x 256 grid. ``none``: there is no terrain (no block, no
    chunk, or no square size yet) or the position is not finite.
    """
    square = _num(getattr(terrain, "square_size", 0))
    if square <= 0 or not getattr(terrain, "chunks", None):
        return TerrainSample(None, NONE)
    fx, fy = _num(x, math.nan), _num(y, math.nan)
    if math.isnan(fx) or math.isnan(fy):
        return TerrainSample(None, NONE)
    ox, oy = terrain.origin
    gx, gy = (fx - ox) / square, (fy - oy) / square
    side = 256
    if gx < 0 or gy < 0 or gx > side - 1 or gy > side - 1:
        return TerrainSample(None, OUTSIDE)
    sx, sy = int(math.floor(gx)), int(math.floor(gy))
    sx, sy = min(sx, side - 2), min(sy, side - 2)
    tx, ty = gx - sx, gy - sy
    cell = terrain.is_hole(sx, sy)
    if cell is None:
        return TerrainSample(None, MISSING)
    corners = [terrain.height(sx + dx, sy + dy) for dy in (0, 1) for dx in (0, 1)]
    if any(c is None for c in corners):
        return TerrainSample(None, MISSING)
    if cell:
        return TerrainSample(None, HOLE)
    h00, h10, h01, h11 = corners
    height = (h00 * (1 - tx) + h10 * tx) * (1 - ty) + (h01 * (1 - tx) + h11 * tx) * ty
    return TerrainSample(float(height), OK)


def terrain_bounds(terrain: Any) -> Optional[Tuple[float, float, float, float]]:
    """(min_x, min_y, max_x, max_y) a walker may stand in, None without a terrain."""
    square = _num(getattr(terrain, "square_size", 0))
    if square <= 0 or not getattr(terrain, "chunks", None):
        return None
    ox, oy = terrain.origin
    far = 255.0 - EDGE_MARGIN
    return ox + EDGE_MARGIN * square, oy + EDGE_MARGIN * square, ox + far * square, oy + far * square


# -- input -----------------------------------------------------------------------------------------------------


class Drive(NamedTuple):
    forward: float
    strafe: float
    turn: float
    vertical: float
    look_keys: float
    jump: bool
    run: bool
    d_yaw: float
    d_pitch: float
    zoom: float = 0.0            # third-person zoom steps; positive moves the camera away


class InputState:
    """What the player is asking for. glfw callbacks (or a demo script) write it; the controller reads it.

    Held axes persist until set again; look deltas and the one-shot requests (camera cycle, HUD toggle,
    jump edge) are consumed by the tick that reads them. Every setter ignores a non-finite value.
    """

    def __init__(self) -> None:
        self.forward = 0.0
        self.strafe = 0.0
        self.turn = 0.0            # turn keys, -1 left .. 1 right
        self.look_keys = 0.0       # pitch keys, -1 down .. 1 up
        self.vertical = 0.0        # fly: -1 down .. 1 up; walk without terrain: the same
        self.jump = False
        self.run = False
        self.chat = ChatEntry()
        self.hud_visible = True
        self.names_visible = False    # debugging: a label over every object, not only players and text
        self._look_yaw = 0.0
        self._look_pitch = 0.0
        self._zoom = 0.0
        self._cycle = False

    def set_move(self, forward: Any = None, strafe: Any = None, turn: Any = None, vertical: Any = None,
                 look_keys: Any = None) -> None:
        if forward is not None:
            self.forward = _axis(forward)
        if strafe is not None:
            self.strafe = _axis(strafe)
        if turn is not None:
            self.turn = _axis(turn)
        if vertical is not None:
            self.vertical = _axis(vertical)
        if look_keys is not None:
            self.look_keys = _axis(look_keys)

    def add_look(self, d_yaw: Any, d_pitch: Any) -> None:
        """Mouse look, radians; pitch positive looks up."""
        self._look_yaw += _num(d_yaw)
        self._look_pitch += _num(d_pitch)

    def add_zoom(self, steps: Any) -> None:
        """Third-person zoom (scroll wheel, [ and ]): positive steps move the camera away."""
        self._zoom += _num(steps)

    def request_cycle_camera(self) -> None:
        self._cycle = True

    def toggle_hud(self) -> None:
        self.hud_visible = not self.hud_visible

    def toggle_names(self) -> None:
        self.names_visible = not self.names_visible

    def take_look(self) -> Tuple[float, float]:
        out = (self._look_yaw, self._look_pitch)
        self._look_yaw = self._look_pitch = 0.0
        return out

    def take_cycle(self) -> bool:
        out, self._cycle = self._cycle, False
        return out

    def drive(self) -> "Drive":
        """This tick's held axes, one-shot jump and look deltas, consumed; every one is zero while a chat entry is
        open. Every camera path (the controller and the free camera) reads input through here."""
        d_yaw, d_pitch = self.take_look()
        zoom, self._zoom = self._zoom, 0.0
        if self.chat.active:
            return Drive(0.0, 0.0, 0.0, 0.0, 0.0, False, False, 0.0, 0.0, 0.0)
        return Drive(self.forward, self.strafe, self.turn, self.vertical, self.look_keys, self.jump, self.run,
                     d_yaw, d_pitch, zoom)

    def release_all(self) -> None:
        """Forget held keys (the window lost focus, or chat opened)."""
        self.forward = self.strafe = self.turn = self.vertical = self.look_keys = 0.0
        self.jump = self.run = False


# -- the controller --------------------------------------------------------------------------------------------


@dataclass
class Pose:
    """One tick's result. ``position`` is the own object's (feet), ``yaw`` its facing, ``eye`` the view."""

    position: Vec3
    yaw: float
    eye: Vec3
    eye_yaw: float
    eye_pitch: float
    moved: bool                 # the own object's transform changed this tick (report it)
    avatar_visible: bool
    ground: str                 # the terrain status under the walker
    grounded: bool


class Controller:
    """Walks, turns and flies; yaw 0 faces +y and a positive yaw turns toward +x (clockwise from above)."""

    def __init__(self, scale: Scale, position: Vec3 = (0.0, 0.0, 0.0), yaw: float = 0.0,
                 own_is_camera: bool = False) -> None:
        self.scale = scale
        self.position: Vec3 = tuple(_num(c) for c in position)  # type: ignore[assignment]
        self.yaw = _num(yaw) % math.tau
        self.pitch = 0.0 if own_is_camera else THIRD_PERSON_PITCH
        self.facing = self.yaw          # the character's heading (reported); self.yaw is the camera's heading
        self.own_is_camera = own_is_camera
        self.cam_heights = CHASE_HEIGHTS
        self._anchor: Optional[Vec3] = None      # the smoothed point the third-person camera orbits
        self._anchor_v: Vec3 = (0.0, 0.0, 0.0)
        self.mode = MODE_FREE if own_is_camera else MODE_THIRD
        self.vz = 0.0
        self.grounded = False
        self.fly_position: Vec3 = self.position
        self.speed_scale = 1.0
        self.last_solid_z = self.position[2]
        self.ground = NONE
        #: What the walk collides with (:class:`pyreborn3d.collide.Obstacles`), None for nothing.
        self.obstacles: Any = None
        #: Predict the server's walls (obstacles, cliff squares, the axis-separated slide). False: only a rise too
        #: steep for one step stops the walk, as before any prediction (the play loop decides, ``Play(collision)``).
        self.predict = True
        self._intent: Tuple[float, float] = (0.0, 0.0)       # this tick's walk direction, unit or zero
        self._refused: Optional[Tuple[float, float]] = None   # unit direction the server refused
        self._refused_intent: Tuple[float, float] = (0.0, 0.0)
        self._refused_at: Vec3 = self.position
        self._speed = scale.walk_speed                       # how fast the last walk step went for

    # -- setup ---------------------------------------------------------------

    def set_scale(self, scale: Scale) -> None:
        self.scale = scale

    def place(self, position: Any, yaw: Optional[float] = None, camera: Optional[bool] = None) -> None:
        """Seat the walker at a position the server (or the spawn) gave; falls until it finds ground.

        A Camera control object (``camera`` True, or None to keep what was last said) is the eye: its flight
        position is seated too, so a server move is not undone by the cached flight state.
        """
        self.position = tuple(_num(c, self.position[i]) for i, c in enumerate(position))  # type: ignore[assignment]
        if yaw is not None:
            self.yaw = _num(yaw, self.yaw) % math.tau
            self.facing = self.yaw
        self._anchor = None                         # the camera snaps to the new place
        if camera is not None:
            self.own_is_camera = camera
        if self.own_is_camera:
            self.mode = MODE_FREE
            self.fly_position = self.position
        self.vz = 0.0
        self.grounded = False
        self.last_solid_z = self.position[2]

    def correct(self, position: Any) -> None:
        """The server put the walker at ``position`` while it walks (a refused step): take it at once, keeping
        the fall state and the camera's glide, so a short correction is not a jolt."""
        self.position = tuple(_num(c, self.position[i]) for i, c in enumerate(position))  # type: ignore[assignment]
        if self.own_is_camera:
            self.fly_position = self.position

    def refused_step_limit(self, round_trip: Optional[float] = None) -> float:
        """The longest correction that is a refused step (REFUSED_SLACK_S, REFUSED_STEP_M)."""
        if round_trip is None or not math.isfinite(round_trip) or round_trip < 0:
            return REFUSED_STEP_M
        return self._speed * (round_trip + REFUSED_SLACK_S)

    def refuse(self, direction: Any, round_trip: Optional[float] = None) -> bool:
        """The server refused the walk toward ``direction`` (x, y; the prediction minus the corrected position):
        keep out of it while the input stays the same (LATCH_TURN). False when the direction is unusable, the
        correction is longer than a step (:meth:`refused_step_limit`), or it does not pull back against the walk
        (REFUSED_ANGLE): then it was no refused step."""
        dx, dy = _num(direction[0]), _num(direction[1])
        n = math.hypot(dx, dy)
        if (n < 1e-9 or n > self.refused_step_limit(round_trip) or self._intent == (0.0, 0.0)
                or (dx * self._intent[0] + dy * self._intent[1]) / n < math.cos(REFUSED_ANGLE)):
            self._refused = None
            return False
        self._refused = (dx / n, dy / n)
        self._refused_intent = self._intent
        self._refused_at = self.position
        return True

    @property
    def refused(self) -> Optional[Tuple[float, float]]:
        return self._refused

    def seat_view(self, yaw: float, pitch: float) -> None:
        """Take over a view the scripts had: ``yaw`` and ``pitch`` in the camera's sense (positive pitch looks
        up), so a hand-back does not snap the view. A Camera control object faces where it looks."""
        self.yaw = _num(yaw, self.yaw) % math.tau
        limit = math.radians(89.0)
        self.pitch = min(max(_num(pitch, self.pitch), -limit), limit)
        if self.own_is_camera:
            self.facing = self.yaw

    def set_mode(self, mode: str) -> None:
        if mode not in MODES or mode == self.mode:
            return
        if mode == MODE_FREE:
            self.fly_position = self.eye_for(self.mode)
        self.mode = mode
        self._anchor = None
        if mode == MODE_THIRD:
            self.pitch = THIRD_PERSON_PITCH
        elif mode == MODE_FIRST:
            self.pitch = 0.0
            self.yaw = self.facing                  # the view starts where the character faces

    def zoom(self, steps: Any) -> None:
        """Move the third-person camera by ``steps`` (positive: away), within the zoom bounds."""
        n = max(-MAX_ZOOM_STEPS, min(MAX_ZOOM_STEPS, _num(steps)))
        self.cam_heights = min(max(self.cam_heights * ZOOM_STEP ** n, CAM_MIN_HEIGHTS), CAM_MAX_HEIGHTS)

    def cycle_mode(self) -> str:
        self.set_mode(MODES[(MODES.index(self.mode) + 1) % len(MODES)])
        return self.mode

    # -- eye -----------------------------------------------------------------

    def _head(self) -> Vec3:
        return (self.position[0], self.position[1], self.position[2] + self.scale.eye_height)

    def eye_for(self, mode: str, terrain: Any = None, smoothed: bool = True) -> Vec3:
        if mode == MODE_FREE:
            return self.fly_position
        head = self._head()
        if mode == MODE_FIRST:
            return head
        look = self._anchor if smoothed and self._anchor is not None else head
        cp = math.cos(self.pitch)
        d = self.cam_heights * self.scale.height
        eye = (look[0] - math.sin(self.yaw) * cp * d, look[1] - math.cos(self.yaw) * cp * d,
               look[2] - math.sin(self.pitch) * d)
        if terrain is not None:
            eye = self._clear_of_terrain(head, eye, terrain)
        return eye

    def _clear_of_terrain(self, head: Vec3, eye: Vec3, terrain: Any) -> Vec3:
        """Pull the eye in along the line to the head when terrain is in the way, then lift it above the ground."""
        margin = self.scale.chase_clearance
        for k in range(1, LINE_SAMPLES + 1):
            f = k / LINE_SAMPLES
            p = tuple(h + (e - h) * f for h, e in zip(head, eye))
            g = sample_terrain(terrain, p[0], p[1]).height
            if g is not None and p[2] < g + margin:
                f = max((k - 1) / LINE_SAMPLES, MIN_PULL_IN)
                eye = tuple(h + (e - h) * f for h, e in zip(head, eye))   # type: ignore[assignment]
                break
        g = sample_terrain(terrain, eye[0], eye[1]).height
        if g is not None and eye[2] < g + margin:
            eye = (eye[0], eye[1], g + margin)
        return eye

    def _follow(self, dt: float) -> None:
        """Advance the camera target toward the head: critically damped, so it lags a start and settles after a
        stop, whatever the frame rate. A target far from the head (a teleport) snaps."""
        head = self._head()
        a = self._anchor
        if a is None or math.dist(a, head) > FOLLOW_SNAP_HEIGHTS * self.scale.height:
            self._anchor, self._anchor_v = head, (0.0, 0.0, 0.0)
            return
        if dt <= 0:
            return
        w = FOLLOW_OMEGA
        e = math.exp(-w * dt)
        pos, vel = [], []
        for i in range(3):
            d = a[i] - head[i]
            t = self._anchor_v[i] + w * d
            pos.append(head[i] + (d + t * dt) * e)
            vel.append((self._anchor_v[i] - w * t * dt) * e)
        self._anchor, self._anchor_v = tuple(pos), tuple(vel)  # type: ignore[assignment]

    # -- the tick ------------------------------------------------------------

    def update(self, dt: Any, inp: InputState, terrain: Any = None, own_is_camera: bool = False) -> Pose:
        """Advance one tick of ``dt`` seconds (non-finite or non-positive: no time passes)."""
        dt = _num(dt)
        dt = 0.0 if dt <= 0 else min(dt, MAX_DT)
        self.own_is_camera = own_is_camera
        if own_is_camera:
            self.facing = self.yaw
        if own_is_camera and self.mode != MODE_FREE:
            self.mode = MODE_FREE                   # the eye IS the object: it starts where the object is
            self.fly_position = self.position
        chatting = inp.chat.active
        if inp.take_cycle() and not own_is_camera and not chatting:
            self.cycle_mode()
        d = inp.drive()
        fwd, strafe, turn, vert, lk, jump, run = d.forward, d.strafe, d.turn, d.vertical, d.look_keys, d.jump, d.run
        self.yaw = (self.yaw + d.d_yaw + turn * TURN_RATE * dt) % math.tau
        lo, hi = (THIRD_PITCH_MIN, THIRD_PITCH_MAX) if self.mode == MODE_THIRD else (-PITCH_LIMIT, PITCH_LIMIT)
        self.pitch = min(max(self.pitch + d.d_pitch + lk * TURN_RATE * dt, lo), hi)
        if d.zoom and self.mode == MODE_THIRD:
            self.zoom(d.zoom)
        before = (self.position, self.facing)
        if self.mode == MODE_FREE:
            self._fly(dt, fwd, strafe, vert, run)
            if own_is_camera:
                self.position = self.fly_position
        else:
            self._walk(dt, fwd, strafe, vert, jump, run, terrain)
        if self.mode == MODE_THIRD:
            self._turn_facing(dt, fwd, strafe)
            self._follow(dt)
        else:
            self._anchor = None
            if self.mode == MODE_FIRST or own_is_camera:
                self.facing = self.yaw              # the mouse turns the character (or the camera) directly
        own_moved = own_is_camera and self.mode == MODE_FREE and (self.position, self.facing) != before
        moved = own_moved or (self.mode != MODE_FREE and (self.position, self.facing) != before)
        eye = self.eye_for(self.mode, terrain)
        return Pose(position=self.position, yaw=self.facing, eye=eye, eye_yaw=self.yaw, eye_pitch=self.pitch,
                    moved=moved, avatar_visible=self.mode != MODE_FIRST and not own_is_camera,
                    ground=self.ground, grounded=self.grounded)

    def _turn_facing(self, dt: float, fwd: float, strafe: float) -> None:
        """Turn the character toward its direction of travel (relative to the camera), at a bounded rate."""
        vx = math.sin(self.yaw) * fwd + math.cos(self.yaw) * strafe
        vy = math.cos(self.yaw) * fwd - math.sin(self.yaw) * strafe
        if math.hypot(vx, vy) < 1e-6:
            return
        gap = (math.atan2(vx, vy) - self.facing + math.pi) % math.tau - math.pi
        step = FACING_TURN_RATE * dt
        self.facing = (self.facing + max(-step, min(step, gap))) % math.tau

    def _keep_out(self, vx: float, vy: float) -> Tuple[float, float]:
        """The walk direction without its part into a refused direction (:meth:`refuse`); the latch lets go
        when the input stops or turns, or the walker has moved on."""
        n = math.hypot(vx, vy)
        self._intent = (vx / n, vy / n) if n > 1e-9 else (0.0, 0.0)
        d = self._refused
        if d is None:
            return vx, vy
        ix, iy = self._intent
        rx, ry = self._refused_intent
        if (n <= 1e-9 or ix * rx + iy * ry < math.cos(LATCH_TURN)
                or math.dist(self.position[:2], self._refused_at[:2]) > LATCH_RELEASE_HEIGHTS * self.scale.height):
            self._refused = None
            return vx, vy
        into = vx * d[0] + vy * d[1]
        return (vx - into * d[0], vy - into * d[1]) if into > 0 else (vx, vy)

    def _collide(self, x: float, y: float, z: float, nx: float, ny: float, terrain: Any) -> Tuple[float, float]:
        """Where the step from (x, y) to (nx, ny) stops: the obstacles and the terrain's cliff squares, slid along
        axis by axis (:func:`pyreborn3d.collide.slide`); then a rise too steep to climb in one step stops it."""
        sc = self.scale
        obstacles = self.obstacles
        half = BODY_HALF_HEIGHTS * sc.height
        terrain_on = sample_terrain(terrain, x, y).status != NONE

        def free(px: float, py: float) -> bool:
            if obstacles is not None and obstacles.blocked(px, py):
                return False
            if terrain_on and cliff_under(terrain, px, py, half):
                return False
            if self.grounded:
                h = sample_terrain(terrain, px, py)
                if h.status == OK and h.height - z > sc.step_up:
                    return False                    # a wall: the rise is too steep to climb
            return True

        if not free(x, y):
            return nx, ny               # already inside: the server places a blocked mover, not the prediction
        return slide((x, y), (nx, ny), free, max(half, 1e-3))

    def _fly(self, dt: float, fwd: float, strafe: float, vert: float, boost: bool) -> None:
        speed = self.scale.fly_speed * self.speed_scale * (BOOST_FACTOR if boost else 1.0) * dt
        cp = math.cos(self.pitch)
        fx, fy, fz = math.sin(self.yaw) * cp, math.cos(self.yaw) * cp, math.sin(self.pitch)
        rx, ry = math.cos(self.yaw), -math.sin(self.yaw)
        x, y, z = self.fly_position
        self.fly_position = (x + (fx * fwd + rx * strafe) * speed, y + (fy * fwd + ry * strafe) * speed,
                             z + (fz * fwd + vert) * speed)

    def _walk(self, dt: float, fwd: float, strafe: float, vert: float, jump: bool, run: bool,
              terrain: Any) -> None:
        sc = self.scale
        x, y, z = self.position
        vx = math.sin(self.yaw) * fwd + math.cos(self.yaw) * strafe
        vy = math.cos(self.yaw) * fwd - math.sin(self.yaw) * strafe
        n = math.hypot(vx, vy)
        if n > 1.0:
            vx, vy = vx / n, vy / n
        vx, vy = self._keep_out(vx, vy)
        speed = sc.run_speed if run else sc.walk_speed
        self._speed = speed
        nx, ny = x + vx * speed * dt, y + vy * speed * dt
        bounds = terrain_bounds(terrain)
        if bounds is not None and bounds[0] <= x <= bounds[2] and bounds[1] <= y <= bounds[3]:
            nx, ny = min(max(nx, bounds[0]), bounds[2]), min(max(ny, bounds[1]), bounds[3])
        if (nx, ny) != (x, y) and self.predict:
            nx, ny = self._collide(x, y, z, nx, ny, terrain)
        here = sample_terrain(terrain, nx, ny)
        if here.status == OK and (nx, ny) != (x, y) and self.grounded and here.height - z > sc.step_up:
            nx, ny = x, y                           # a wall: the rise is too steep to climb
            here = sample_terrain(terrain, nx, ny)
        self.ground = here.status
        if here.status == OK:
            ground = here.height
            self.last_solid_z = ground
            if jump and self.grounded:
                self.vz, self.grounded = sc.jump_speed, False
            if self.grounded and z - ground <= sc.step_down:
                z, self.vz = ground, 0.0
            else:
                self.grounded = False
                self.vz -= sc.gravity * dt
                z += self.vz * dt
                if z <= ground:
                    z, self.vz, self.grounded = ground, 0.0, True
        elif here.status == HOLE:
            self.grounded = False
            self.vz -= sc.gravity * dt
            z += self.vz * dt
            floor = self.last_solid_z - sc.fall_limit
            if z <= floor:                            # no more falling: rest on the floor value, stably
                z, self.vz = floor, 0.0
        elif here.status == NONE:
            z += vert * sc.fly_speed * self.speed_scale * dt   # no terrain: a flat plane the walker can lift off
            self.vz, self.grounded = 0.0, False
        else:                                       # missing chunk or outside the grid: hold the height
            self.vz = 0.0
        self.position = (nx, ny, z)


# -- what server scripts read while they drive the control object ---------------------------------------------
#
# Conveniences of this client (the real 5.12 client has none of them): while scripts drive, W/A/S/D are also
# presented to the scripts as the arrow keys, and a gamepad is translated into the keys and the mouse the hosted
# server's scripts poll (scratchpad/3d-client/hosted-server-scripts.md section 2: arrows walk, Shift walks
# slowly, right-button drag orbits, F8 toggles walk / free camera, Page Up / Page Down rise and sink in the free
# camera). Key codes are Windows virtual-key numbers, as ``keydown2`` takes them.

VK_SHIFT, VK_PRIOR, VK_NEXT = 0x10, 0x21, 0x22
VK_LEFT, VK_UP, VK_RIGHT, VK_DOWN = 0x25, 0x26, 0x27, 0x28
VK_F8 = 0x77
#: W/A/S/D (VK = upper-case ASCII) -> the arrow they stand for while scripts drive.
WASD_ARROWS = {ord("W"): VK_UP, ord("A"): VK_LEFT, ord("S"): VK_DOWN, ord("D"): VK_RIGHT}
#: Left stick: below this tilt (after the dead zone) no arrow is held; below PAD_SLOW_BELOW Shift is held too.
PAD_ARROW_THRESHOLD = 0.3
PAD_SLOW_BELOW = 0.7
#: A stick direction holds an arrow when its share along that arrow is above this (about 67 degrees either side,
#: so diagonals hold two arrows).
PAD_ARROW_SHARE = 0.38
#: Right stick at full tilt moves the presented mouse this many pixels per second (the scripts turn 0.003 rad per
#: pixel and clamp a tick to 100 px, so this is about 1.8 rad/s).
PAD_DRAG_PX_PER_S = 600.0
PAD_DRAG_LIMIT = 1.0e5            # the accumulated offset wraps back inside this
PAD_TRIGGER_HELD = 0.5            # trigger 0..1


class ScriptKeys(NamedTuple):
    """One frame of script-facing input: held VK codes, the right button, and the offset the pad's right stick
    has moved the presented mouse by (added to the real cursor, so a drag never jumps)."""

    keys: FrozenSet[int]
    right: bool
    offset: Tuple[float, float]


def _pad_axis(axes: Sequence[Any], i: int, rest: float = 0.0) -> float:
    try:
        v = float(axes[i])
    except (TypeError, ValueError, IndexError, OverflowError):
        return rest
    return v if math.isfinite(v) and abs(v) <= 1.0 + 1e-6 else rest


class ButtonEdges:
    """Rising-edge latch for a pad button mapped to a key the scripts treat as a TOGGLE.

    The scripts poll such a key as a level once per script pass, so a button held for many frames would flip
    the toggle many times. :meth:`update` is called every frame with the button's state: a press (up to down)
    latches, and the latch stays presented until :meth:`consumed` says a script pass has seen it, so the key
    reaches exactly one pass per press, even when a frame runs no pass."""

    def __init__(self) -> None:
        self._down = False
        self._pending = False

    def update(self, down: bool) -> bool:
        if down and not self._down:
            self._pending = True
        self._down = bool(down)
        return self._pending

    def consumed(self) -> None:
        """A script pass has run: the latched press was seen."""
        self._pending = False


def script_input(held_vk: Iterable[int], pad_axes: Optional[Sequence[Any]] = None,
                 pad_buttons: Optional[Sequence[Any]] = None, dt: Any = 0.0,
                 offset: Tuple[float, float] = (0.0, 0.0), *, drives: bool = True, suppressed: bool = False,
                 invert_y: bool = False, dead_zone: float = 0.15,
                 edges: Optional[ButtonEdges] = None) -> ScriptKeys:
    """The keys, right button and mouse offset the scripts see this frame.

    ``held_vk``: keyboard keys held (VK codes). ``pad_axes``/``pad_buttons``: one gamepad reading in glfw's
    standard layout (None without a pad). ``drives``: scripts drive the control object (the W/A/S/D and gamepad
    translations apply only then). ``suppressed``: a chat entry or GUI text field has the keyboard: nothing is
    held and the offset stays. ``edges``: the caller's :class:`ButtonEdges` for the Triangle button, which
    presents F8 (a toggle in the scripts) once per press, not for as long as the button is down; without one
    each call is its own first press.
    """
    if suppressed:
        return ScriptKeys(frozenset(), False, offset)
    keys = set()
    for code in held_vk:
        try:
            keys.add(int(code))
        except (TypeError, ValueError, OverflowError):
            continue
    right = False
    ox, oy = offset
    if not drives:
        return ScriptKeys(frozenset(keys), False, offset)
    keys.update(arrow for letter, arrow in WASD_ARROWS.items() if letter in keys)
    if pad_axes is None and pad_buttons is None:
        return ScriptKeys(frozenset(keys), False, offset)
    from .gamepad import (AXIS_L2, AXIS_LX, AXIS_LY, AXIS_R2, AXIS_RX, AXIS_RY, BTN_TRIANGLE, stick)
    axes = pad_axes or ()
    buttons = pad_buttons or ()
    lx, ly = stick(_pad_axis(axes, AXIS_LX), _pad_axis(axes, AXIS_LY), dead_zone)
    mag = math.hypot(lx, ly)
    if mag >= PAD_ARROW_THRESHOLD:
        sx, sy = lx / mag, -ly / mag            # stick up is -1 on glfw's Y
        if sy > PAD_ARROW_SHARE:
            keys.add(VK_UP)
        if sy < -PAD_ARROW_SHARE:
            keys.add(VK_DOWN)
        if sx > PAD_ARROW_SHARE:
            keys.add(VK_RIGHT)
        if sx < -PAD_ARROW_SHARE:
            keys.add(VK_LEFT)
        if mag < PAD_SLOW_BELOW:
            keys.add(VK_SHIFT)
    rx, ry = stick(_pad_axis(axes, AXIS_RX), _pad_axis(axes, AXIS_RY), dead_zone)
    step = _num(dt)
    step = min(step, MAX_DT) if step > 0 else 0.0
    if rx or ry:
        right = True
        ox += rx * PAD_DRAG_PX_PER_S * step
        oy += (-ry if invert_y else ry) * PAD_DRAG_PX_PER_S * step
        ox = math.remainder(ox, PAD_DRAG_LIMIT) if abs(ox) > PAD_DRAG_LIMIT else ox
        oy = math.remainder(oy, PAD_DRAG_LIMIT) if abs(oy) > PAD_DRAG_LIMIT else oy

    def pressed(b: int) -> bool:
        try:
            return bool(buttons[b])
        except (IndexError, TypeError):
            return False
    if (edges if edges is not None else ButtonEdges()).update(pressed(BTN_TRIANGLE)):
        keys.add(VK_F8)
    if (_pad_axis(axes, AXIS_L2, -1.0) + 1.0) / 2.0 > PAD_TRIGGER_HELD:
        keys.add(VK_NEXT)
    if (_pad_axis(axes, AXIS_R2, -1.0) + 1.0) / 2.0 > PAD_TRIGGER_HELD:
        keys.add(VK_PRIOR)
    return ScriptKeys(frozenset(keys), right, (ox, oy))
