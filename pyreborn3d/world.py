"""Client-side model of a 3D world, filled from ``link3d`` events.

Pure Python, no graphics imports: a renderer reads this model and registers a
listener (:meth:`World.add_listener`) to learn what changed. The model keeps
its own copies of everything the link hands over, so a later link update never
mutates a value a renderer is holding.

Script overrides: when server scripts run, :attr:`World.overrides` holds their
:class:`~pyreborn3d.scripts.scene_overrides.SceneOverrides`. A written member wins over the
ghost's value for as long as it is set (:func:`effective_object`); the entry is dropped when the
ghost is deleted and when a ghost index is created again (index reuse), so a new object never
inherits another's pose. Sky and Sun writes feed the client's own lighting through
:func:`effective_environment`. Both functions validate every value again (they are the renderer's
boundary): non-finite numbers fall back to the ghost or default value, magnitudes are clamped.
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from typing import Any, Callable, Deque, Dict, List, Optional, Set, Tuple

from reborn_protocol.link3d import (CameraSelected, Connected, ControlObject, Disconnected, FieldOfView,
                                    GhostCreated, GhostDeleted, GhostUpdated, LoginStep, Rejected, RemoteCommand,
                                    TerrainChunkReceived, TextChannelMessage)
from reborn_protocol.link3d.objects import (MOVETYPES, CameraState, GameObjectState, ReplicatorState, SkyState, SunState,
                                            TerrainBlockState, WaterBlockState)
from reborn_protocol.link3d.terrain import HEIGHT_UNITS_PER_METRE, TerrainChunk

import math

from . import sanitize
from .cover import Cover
from .sanitize import clean_text

Vec3 = Tuple[float, float, float]

CHUNKS_PER_SIDE = 16
CHUNK_SQUARES = 16
SQUARES_PER_SIDE = CHUNKS_PER_SIDE * CHUNK_SQUARES
TOTAL_CHUNKS = CHUNKS_PER_SIDE * CHUNKS_PER_SIDE
#: Bounded histories kept for a renderer or a log line.
HISTORY = 64


@dataclass
class WorldChange:
    """One change, as delivered to listeners. ``key`` is a ghost index, a chunk ``(x, y)`` or None."""

    kind: str
    key: Any = None


@dataclass
class WorldObject:
    """A ghosted GameObject or Camera (other classes are tracked by class and index only)."""

    index: int
    class_name: str
    name: str = ""
    shape: str = ""
    skin: str = ""
    position: Vec3 = (0.0, 0.0, 0.0)
    axis: Vec3 = (0.0, 0.0, 1.0)
    angle: float = 0.0
    scale: Vec3 = (0.0, 0.0, 0.0)
    nickname: str = ""
    nick_color: Tuple[int, int, int, int] = (255, 255, 255, 255)
    chat: str = ""
    flags: int = 0
    camera_mode: int = 0
    follow_ghost: int = -1
    #: Section 6/7 (see :meth:`motion_target`): the movement type ("interpolate", "list", "rigid", or "" for none),
    #: the position its movement data carries, and which of that and the section 5 transform arrived last.
    movetype: str = ""
    move_target: Optional[Vec3] = None
    move_latest: bool = False
    raw_bit_length: int = 0   # for classes the link does not decode

    def load(self, state: Any, bit_length: int = 0) -> None:
        obj = state.object if isinstance(state, CameraState) else state
        if isinstance(state, CameraState):
            self.camera_mode = int(state.mode) if sanitize.finite(state.mode) else 0
            self.follow_ghost = int(state.follow_ghost) if sanitize.finite(state.follow_ghost) else -1
        if isinstance(obj, GameObjectState):
            self.name = clean_text(obj.name, sanitize.NAME_MAX)
            self.shape = clean_text(obj.shape, sanitize.NAME_MAX)
            self.skin = clean_text(obj.skin, sanitize.NAME_MAX)
            # a non-finite value keeps the previous one; magnitudes are clamped (see sanitize)
            before = self.position
            self.position = sanitize.checked_vec3(obj.position, self.position, sanitize.POSITION_LIMIT)
            self._load_movement(obj, self.position != before)
            self.axis = sanitize.checked_vec3(obj.axis, self.axis, 1.0)
            self.angle = sanitize.checked_angle(obj.angle, self.angle)
            self.scale = sanitize.checked_vec3(obj.scale, self.scale, sanitize.SCALE_LIMIT)
            self.nickname = clean_text(obj.nickname, sanitize.NAME_MAX)
            self.nick_color = sanitize.checked_colour(obj.nick_color, self.nick_color)
            self.chat = clean_text(obj.chat, sanitize.CHAT_MAX)
            self.flags = int(obj.flags) & 0xFFFFFFFF
        else:
            self.raw_bit_length = bit_length


    def _load_movement(self, obj: Any, transform_changed: bool) -> None:
        """Keep the movement type and the movement data's position. The object's own transform and the movement
        position are two sources for where it is; the one that changed last is the target (a rigid object only
        ever changes its movement data, a list object may carry the position in either)."""
        kind = obj.movetype if getattr(obj, "has_movement", False) and obj.movetype in MOVETYPES else ""
        self.movetype = kind
        if not kind or not getattr(obj, "has_movement_data", False):
            self.move_target, self.move_latest = None, False
            return
        target = sanitize.checked_vec3(obj.movement.position, self.move_target or self.position, sanitize.POSITION_LIMIT)
        if self.move_target is None or target != self.move_target:
            self.move_target, self.move_latest = target, True
        elif transform_changed:
            self.move_latest = False

    def motion_target(self) -> Vec3:
        """Where this object is going: the movement data's position when that is the latest word from the server
        (movetype interpolate, rigid or list), else the section 5 position."""
        return self.move_target if (self.move_latest and self.move_target is not None) else self.position

    @property
    def jumps(self) -> bool:
        """movetype list: the real client jumps onto each target instead of gliding (lab, 5.12)."""
        return self.movetype == "list"


class Terrain:
    """256 x 256 squares in 16 x 16 chunks of 16 x 16 squares."""

    def __init__(self) -> None:
        self.present = False          # a TerrainBlock ghost exists
        self.name = ""
        self._square_size = 0         # metres per square (0 until the block says)
        self.chunks: Dict[Tuple[int, int], TerrainChunk] = {}
        self.dirty: Set[Tuple[int, int]] = set()
        # Bumped by everything the ground answer of a point depends on: a chunk whose data changed and the square
        # size (which also places the grid origin). The cover restarts when it moves; a chunk that arrives
        # identical to the one held does not move it.
        self.revision = 0

    @property
    def square_size(self) -> int:
        return self._square_size

    @square_size.setter
    def square_size(self, value: int) -> None:
        if value != self._square_size:
            self._square_size = value
            self.revision += 1

    @property
    def chunk_count(self) -> int:
        return len(self.chunks)

    @property
    def origin(self) -> Tuple[float, float]:
        """World x, y of square (0, 0): the grid is centred on the origin."""
        return (-128.0 * self.square_size, -128.0 * self.square_size)

    def set_chunk(self, x: int, y: int, chunk: TerrainChunk) -> None:
        if self.chunks.get((x, y)) != chunk:
            self.revision += 1
        self.chunks[(x, y)] = chunk
        self.dirty.add((x, y))

    def take_dirty(self) -> List[Tuple[int, int]]:
        """The chunks changed since the last call, sorted; clears the set."""
        out = sorted(self.dirty)
        self.dirty.clear()
        return out

    def _locate(self, sx: int, sy: int) -> Optional[Tuple[TerrainChunk, int]]:
        if not (0 <= sx < SQUARES_PER_SIDE and 0 <= sy < SQUARES_PER_SIDE):
            return None
        chunk = self.chunks.get((sx // CHUNK_SQUARES, sy // CHUNK_SQUARES))
        if chunk is None:
            return None
        return chunk, (sy % CHUNK_SQUARES) * CHUNK_SQUARES + sx % CHUNK_SQUARES

    def height(self, sx: int, sy: int) -> Optional[float]:
        """Height of square (sx, sy) in metres, None when its chunk has not arrived."""
        hit = self._locate(sx, sy)
        return None if hit is None else hit[0].heights[hit[1]] / HEIGHT_UNITS_PER_METRE

    def material(self, sx: int, sy: int) -> Optional[int]:
        hit = self._locate(sx, sy)
        return None if hit is None else hit[0].materials[hit[1]]

    def is_hole(self, sx: int, sy: int) -> Optional[bool]:
        hit = self._locate(sx, sy)
        return None if hit is None else bool(hit[0].holes[hit[1]])


class World:
    def __init__(self) -> None:
        self.terrain = Terrain()
        self.objects: Dict[int, WorldObject] = {}
        self.class_by_ghost: Dict[int, str] = {}
        self.sun: Optional[SunState] = None
        self.sky: Optional[SkyState] = None
        self.water: Dict[int, WaterBlockState] = {}
        self.cover = Cover()              # replicator ghosts (grass); see pyreborn3d.cover
        self.camera_index = -1            # the Camera ghost the server selected
        self.control_index = -1
        self.control_class = ""
        self.field_of_view = 0
        self.server_time_ms = 0
        self.login_step = 0
        self.connected = False
        self.closed_reason = ""
        self.materials: List[str] = []    # from a "setmaterials" text message
        self.commands: Deque[RemoteCommand] = deque(maxlen=HISTORY)
        self.text_messages: Deque[Any] = deque(maxlen=HISTORY)
        #: The scripts' SceneOverrides (None without a script runtime); see the module docstring.
        self.overrides: Any = None
        self.overrides_dropped = 0
        self._listeners: List[Callable[[WorldChange], None]] = []

    # -- listeners ------------------------------------------------------------

    def add_listener(self, fn: Callable[[WorldChange], None]) -> Callable[[], None]:
        """Call ``fn(WorldChange)`` after every change; returns a remover (idempotent)."""
        self._listeners.append(fn)

        def remove() -> None:
            if fn in self._listeners:
                self._listeners.remove(fn)
        return remove

    def _drop_override(self, index: int) -> None:
        """Forget what scripts wrote to ghost ``index`` (deleted, or the index is a new object now)."""
        store = self.overrides
        objects = getattr(store, "objects", None)
        if not objects or index not in objects:
            return
        store.prune([i for i in objects if i != index])   # prune keeps the store's text accounting right
        self.overrides_dropped += 1

    def _notify(self, kind: str, key: Any = None) -> None:
        change = WorldChange(kind, key)
        for fn in list(self._listeners):
            fn(change)

    # -- queries --------------------------------------------------------------

    @property
    def control_object(self) -> Optional[WorldObject]:
        return self.objects.get(self.control_index)

    @property
    def own_position(self) -> Optional[Vec3]:
        """Position of the control object (a Camera counts), None before there is one."""
        obj = self.control_object
        return None if obj is None else obj.position

    def counts_by_class(self) -> Dict[str, int]:
        out: Dict[str, int] = {}
        for name in self.class_by_ghost.values():
            key = name or "(unnamed)"
            out[key] = out.get(key, 0) + 1
        return dict(sorted(out.items()))

    def set_own_position(self, position: Vec3) -> None:
        """Record a position the client itself moved to (the link sends it)."""
        obj = self.control_object
        if obj is not None:
            obj.position = sanitize.checked_vec3(position, obj.position, sanitize.POSITION_LIMIT)
            self._notify("object_updated", obj.index)

    def set_own_transform(self, position: Vec3, axis: Vec3, angle: float) -> None:
        """Record the facing the client itself chose, with its position (the link sends both)."""
        obj = self.control_object
        if obj is not None:
            obj.axis = sanitize.checked_vec3(axis, obj.axis, 1.0)
            obj.angle = sanitize.checked_angle(angle, obj.angle)
        self.set_own_position(position)

    # -- applying link events -------------------------------------------------

    def apply(self, event: Any) -> None:
        if isinstance(event, (GhostCreated, GhostUpdated)):
            self._apply_ghost(event)
        elif isinstance(event, TerrainChunkReceived):
            if not (0 <= event.x < CHUNKS_PER_SIDE and 0 <= event.y < CHUNKS_PER_SIDE):
                return
            self.terrain.set_chunk(event.x, event.y, event.chunk)
            self._notify("terrain_chunk", (event.x, event.y))
        elif isinstance(event, GhostDeleted):
            self._apply_delete(event.index)
        elif isinstance(event, ControlObject):
            self.control_index = event.index
            self.control_class = event.class_name
            self.server_time_ms = event.server_time_ms
            self._notify("control", event.index)
        elif isinstance(event, CameraSelected):
            self.camera_index = event.index
            self._notify("camera", event.index)
        elif isinstance(event, FieldOfView):
            self.field_of_view = max(0, min(sanitize.FOV_MAX_DEGREES, int(event.degrees)))
            self._notify("fov", event.degrees)
        elif isinstance(event, LoginStep):
            self.login_step = event.step
            self._notify("login_step", event.step)
        elif isinstance(event, Connected):
            self.connected = True
            self._notify("connected")
        elif isinstance(event, (Rejected, Disconnected)):
            self.connected = False
            self.closed_reason = clean_text(event.reason, sanitize.REASON_MAX)
            self._notify("closed", self.closed_reason)
        elif isinstance(event, RemoteCommand):
            self.commands.append(event)
            self._notify("command", event.name)
        elif isinstance(event, TextChannelMessage):
            self.text_messages.append(sanitize.trimmed_message(event.message))
            if event.message.s2 == "setmaterials":
                self.materials = sanitize.parse_materials(event.message)
                self._notify("materials")
            else:
                self._notify("text", clean_text(event.message.s2, sanitize.NAME_MAX))

    def _apply_ghost(self, ev: Any) -> None:
        created = isinstance(ev, GhostCreated)
        cls, st = clean_text(ev.class_name, sanitize.NAME_MAX), ev.state
        self.class_by_ghost[ev.index] = cls
        if isinstance(st, ReplicatorState):
            if self.cover.update(ev.index, cls, st):
                self._notify("cover", ev.index)
        else:
            self.cover.remove(ev.index)        # the index now holds another class
        if cls in ("GameObject", "Camera") and st is not None:
            obj = self.objects.get(ev.index)
            if obj is None or obj.class_name != cls:
                obj = self.objects[ev.index] = WorldObject(ev.index, cls)
                created = True
            if created:
                self._drop_override(ev.index)       # a new ghost on this index: nothing carries over
            obj.load(st)
            self._notify("object_created" if created else "object_updated", ev.index)
        elif cls == "Sun" and isinstance(st, SunState):
            self.sun = st.copy()
            self._notify("sun")
        elif cls == "Sky" and isinstance(st, SkyState):
            self.sky = st.copy()
            self._notify("sky")
        elif cls == "WaterBlock" and isinstance(st, WaterBlockState):
            self.water[ev.index] = st.copy()
            self._notify("water", ev.index)
        elif cls == "TerrainBlock" and isinstance(st, TerrainBlockState):
            t = self.terrain
            t.present = True
            t.name = clean_text(st.name, sanitize.NAME_MAX) or t.name
            if 0 < st.square_size <= sanitize.SQUARE_SIZE_MAX:
                t.square_size = int(st.square_size)
            self._notify("terrain_block")
        else:  # a class the link keeps raw (fxSunLight, the replicators, ...)
            obj = self.objects.get(ev.index)
            if obj is None or obj.class_name != cls:
                obj = self.objects[ev.index] = WorldObject(ev.index, cls)
                created = True
            if created:
                self._drop_override(ev.index)
            obj.raw_bit_length = ev.bit_length
            self._notify("object_created" if created else "object_updated", ev.index)

    def _apply_delete(self, index: int) -> None:
        self._drop_override(index)
        cls = self.class_by_ghost.pop(index, "")
        self.objects.pop(index, None)
        self.water.pop(index, None)
        self.cover.remove(index)
        if index == self.control_index:
            self.control_index = -1
            self.control_class = ""
        if index == self.camera_index:
            self.camera_index = -1
        if cls == "Sun":
            self.sun = None
        elif cls == "Sky":
            self.sky = None
        self._notify("object_deleted", index)


# -- script overrides, resolved and validated (the renderer's boundary) ---------------------------------------

#: A scale component smaller than this (in magnitude) counts as zero; larger than SCALE_LIMIT is clamped.
_TINY = 1e-6


def _vec(value: Any, limit: float) -> Optional[Vec3]:
    try:
        out = tuple(float(c) for c in value[:3])
    except (TypeError, ValueError, IndexError):
        return None
    if len(out) != 3 or not all(math.isfinite(c) for c in out):
        return None
    return tuple(max(-limit, min(limit, c)) for c in out)  # type: ignore[return-value]


def _unit_rgb(value: Any) -> Optional[Tuple[float, float, float]]:
    try:
        out = tuple(float(c) for c in value[:3])
    except (TypeError, ValueError, IndexError):
        return None
    if len(out) != 3 or not all(math.isfinite(c) for c in out):
        return None
    return tuple(min(max(c, 0.0), 1.0) for c in out)  # type: ignore[return-value]


@dataclass
class EffectiveObject:
    """What to draw for one object this frame: the ghost's values with the script overrides on top.

    ``axis``/``angle`` are in the engine's sense (see :mod:`pyreborn3d.render.space`). ``visible`` and
    ``shadow`` are None when no script said. ``pose_in_scale``: a script assigned a vertex shader, so
    ``scale.x`` may carry a pose index meant for that shader rather than a stretch.
    """

    position: Vec3
    axis: Vec3
    angle: float
    scale: Vec3
    shape: str
    visible: Optional[bool] = None
    shadow: Optional[bool] = None
    overridden: bool = False
    pose_in_scale: bool = False


class ResolvedOverride:
    """The validated values of one object override, resolved once per override version.

    ``position``, ``axis``/``angle``, ``scale`` and ``shape`` are None when the override does not carry a usable
    value (the ghost's own stays). ``shader_key``/``shape_key`` are the (vertex, pixel) content and shape hashes
    of its shader pair, None without a pair; they come from the override's stored hashes, never from the text.
    """

    __slots__ = ("version", "position", "axis", "angle", "scale", "shape", "visible", "shadow", "pose_in_scale",
                 "shader_key", "shape_key")

    def __init__(self, ov: Any) -> None:
        self.version = getattr(ov, "version", None)
        self.position: Optional[Vec3] = _vec(ov.position, sanitize.POSITION_LIMIT) if ov.position is not None else None
        self.axis: Optional[Vec3] = None
        self.angle = 0.0
        if ov.euler is not None:
            e = _vec(ov.euler, 4.0 * math.pi)
            if e is not None:
                from .scripts.scene_overrides import object_euler_to_axis_angle
                axis, a = object_euler_to_axis_angle(*e)
                if all(math.isfinite(c) for c in axis) and math.isfinite(a):
                    self.axis, self.angle = tuple(axis), float(a)  # type: ignore[assignment]
        self.scale: Optional[Vec3] = None
        if ov.scale is not None:
            sc = _vec(ov.scale, sanitize.SCALE_LIMIT)
            if sc is not None:
                # (0, 0, 0) is the wire's "unset"; a written zero component would make a degenerate matrix
                self.scale = tuple(c if abs(c) > _TINY else _TINY for c in sc)  # type: ignore[assignment]
        self.shape: Optional[str] = None
        if ov.shape is not None and isinstance(ov.shape, str):
            name = ov.shape.strip()
            if name == "" or (len(name) <= sanitize.NAME_MAX and sanitize.usable_asset_name(name)):
                self.shape = name
        self.visible: Optional[bool] = ov.visible if isinstance(ov.visible, bool) else None
        self.shadow: Optional[bool] = ov.shadow if isinstance(ov.shadow, bool) else None
        shaders = getattr(ov, "shaders", None) or {}
        vs, ps = shaders.get("vertexshader", ""), shaders.get("pixelshader", "")
        self.pose_in_scale = bool(str(vs or "").strip())
        self.shader_key = self.shape_key = None
        if isinstance(vs, str) and vs.strip() and isinstance(ps, str) and ps.strip():
            from .scripts.scene_overrides import shader_hash, shader_shape_hash
            hashes = getattr(ov, "shader_hashes", None) or {}
            shapes = getattr(ov, "shader_shapes", None) or {}
            hv, hp = hashes.get("vertexshader"), hashes.get("pixelshader")
            sv, sp = shapes.get("vertexshader"), shapes.get("pixelshader")
            self.shader_key = (hv or shader_hash(vs), hp or shader_hash(ps))
            self.shape_key = (sv or shader_shape_hash(vs), sp or shader_shape_hash(ps))


def resolved_override(ov: Any) -> ResolvedOverride:
    """The resolved values of ``ov``, cached on the override and keyed by its ``version`` (every script write
    bumps it): the Euler to axis-angle conversion and the validation run once per change, not once per frame.
    An override without a version (a hand-built stand-in) is resolved every time."""
    version = getattr(ov, "version", None)
    hit = getattr(ov, "_resolved", None)
    if hit is not None and version is not None and hit.version == version:
        return hit
    hit = ResolvedOverride(ov)
    if version is not None:
        try:
            ov._resolved = hit
        except AttributeError:
            pass
    return hit


def effective_object(obj: Any, ov: Any = None, position: Optional[Vec3] = None,
                     angle: Optional[float] = None) -> EffectiveObject:
    """``obj`` (a :class:`WorldObject`) with the override ``ov`` (an ObjectOverride or None) applied.

    ``position``/``angle`` are the app's drawn pose (glide) for the ghost values, used when no script
    wrote position or rotation. Every value is checked again (once per override version, see
    :func:`resolved_override`): a non-finite or malformed override field is ignored (the ghost's value
    stays), magnitudes are clamped, a shape must be a usable asset name.
    """
    pos = position if position is not None else obj.position
    ang = angle if angle is not None else obj.angle
    if ov is None:
        return EffectiveObject(position=tuple(pos), axis=tuple(obj.axis), angle=float(ang),  # type: ignore[arg-type]
                               scale=tuple(obj.scale), shape=obj.shape)  # type: ignore[arg-type]
    r = resolved_override(ov)
    rotated = r.axis is not None
    return EffectiveObject(
        position=r.position if r.position is not None else tuple(pos),  # type: ignore[arg-type]
        axis=r.axis if rotated else tuple(obj.axis),  # type: ignore[arg-type]
        angle=r.angle if rotated else float(ang),
        scale=r.scale if r.scale is not None else tuple(obj.scale),  # type: ignore[arg-type]
        shape=r.shape if r.shape is not None else obj.shape,
        visible=r.visible, shadow=r.shadow, overridden=True, pose_in_scale=r.pose_in_scale)


#: Defaults of the client's own lighting (the values the renderer used before scripts could set them).
DEFAULT_LIGHT_TO = (-0.62, -0.48, 0.42)
DEFAULT_AMBIENT = 0.30
DEFAULT_SKY_RGB = (0.55, 0.70, 0.90)
DEFAULT_ZENITH_RGB = (0.18, 0.38, 0.80)
DEFAULT_VISIBLE_DISTANCE = 1000.0
FOG_END_SHARE = 0.85
FOG_START_SHARE = 0.35
MAX_VISIBLE_DISTANCE = 100000.0
MIN_FOG_DISTANCE = 0.05


@dataclass
class EffectiveEnvironment:
    """The lighting and fog of one frame. ``light_to`` points TOWARD the light (unit length)."""

    light_to: Vec3
    sun_rgb: Tuple[float, float, float]
    ambient_rgb: Tuple[float, float, float]
    horizon: Tuple[float, float, float]     # fog colour, clear colour and the sky's horizon
    zenith: Tuple[float, float, float]
    fog_start: float
    fog_end: float
    sky_textures: bool = True
    lit: bool = False                       # a Sun exists (ghost or script values)
    scripted: bool = False


def _env_values(env: Any) -> Dict[str, Any]:
    values = getattr(env, "values", None)
    return values if isinstance(values, dict) else {}


def effective_environment(sky: Any, sun: Any, overrides: Any = None) -> EffectiveEnvironment:
    """The lighting from the ghosts' Sky/Sun states with the scripts' Sky and Sun writes on top.

    Sun ``direction`` is the direction the light travels (the light comes FROM ``-direction``), ``color``
    scales the direct light and ``ambient`` replaces the ambient term. Sky ``fogColor`` (else
    ``fogVolumeColor1``) is the fog and horizon colour, ``skySolidColor`` the zenith colour,
    ``fogVolume1``'s first number (else ``visibleDistance``) the distance of full fog, ``fogDistance``
    where fog starts, and ``useSkyTextures`` false hides the sky box.
    """
    sky_v = _env_values(getattr(overrides, "sky", None)) if overrides is not None else {}
    sun_v = _env_values(getattr(overrides, "sun", None)) if overrides is not None else {}
    # the ghosts' values (the old renderer behaviour)
    horizon, distance = DEFAULT_SKY_RGB, DEFAULT_VISIBLE_DISTANCE
    zenith: Optional[Tuple[float, float, float]] = None
    if sky is not None:
        fog = _unit_rgb(getattr(sky, "fog_color", ())) or (0.0, 0.0, 0.0)
        solid = _unit_rgb(getattr(sky, "solid_color", ())) or (0.0, 0.0, 0.0)
        if any(c > 0.0 for c in fog):
            horizon = fog
        elif any(c > 0.0 for c in solid):
            horizon = solid
        vd = getattr(sky, "visible_distance", 0.0)
        if sanitize.finite(vd) and vd > 1.0:
            distance = min(float(vd), MAX_VISIBLE_DISTANCE)
    fog_end = distance * FOG_END_SHARE
    fog_start = fog_end * FOG_START_SHARE
    # the scripts' Sky
    fog_rgb = _unit_rgb(sky_v.get("fogcolor") or ()) or _unit_rgb(sky_v.get("fogvolumecolor1") or ())
    if fog_rgb is not None:
        horizon = fog_rgb
    solid_rgb = _unit_rgb(sky_v.get("skysolidcolor") or ())
    if solid_rgb is not None:
        zenith = solid_rgb
    full = None
    vol = sky_v.get("fogvolume1")
    if isinstance(vol, (tuple, list)) and vol and sanitize.finite(vol[0]) and float(vol[0]) > 0.0:
        full = float(vol[0])
    elif sanitize.finite(sky_v.get("visibledistance")) and float(sky_v["visibledistance"]) > 0.0:
        full = float(sky_v["visibledistance"])
    if full is not None:
        fog_end = min(max(full, 2.0 * MIN_FOG_DISTANCE), MAX_VISIBLE_DISTANCE)
        fog_start = fog_end * FOG_START_SHARE
    start = sky_v.get("fogdistance")
    if sanitize.finite(start) and 0.0 <= float(start) < fog_end:
        fog_start = float(start)
    fog_start = min(max(fog_start, 0.0), fog_end - MIN_FOG_DISTANCE)
    if zenith is None:
        zenith = tuple(0.25 * h + 0.75 * z for h, z in zip(horizon, DEFAULT_ZENITH_RGB))  # type: ignore[assignment]
    textures = sky_v.get("useskytextures")
    # the scripts' Sun
    light_to: Vec3 = DEFAULT_LIGHT_TO
    direction = sun_v.get("direction")
    d = _vec(direction, 1.0e6) if direction is not None else None
    if d is not None:
        n = math.sqrt(sum(c * c for c in d))
        if n > 1e-9:
            light_to = (-d[0] / n, -d[1] / n, -d[2] / n)
    n = math.sqrt(sum(c * c for c in light_to))
    light_to = (light_to[0] / n, light_to[1] / n, light_to[2] / n)
    sun_rgb = _unit_rgb(sun_v.get("color") or ()) or (1.0 - DEFAULT_AMBIENT,) * 3
    ambient_rgb = _unit_rgb(sun_v.get("ambient") or ()) or (DEFAULT_AMBIENT,) * 3
    return EffectiveEnvironment(
        light_to=light_to, sun_rgb=sun_rgb, ambient_rgb=ambient_rgb,  # type: ignore[arg-type]
        horizon=horizon, zenith=zenith, fog_start=fog_start, fog_end=fog_end,  # type: ignore[arg-type]
        sky_textures=textures is not False, lit=sun is not None or bool(sun_v), scripted=bool(sky_v or sun_v))
