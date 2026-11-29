"""Client-side model of a 3D world, filled from ``link3d`` events.

Pure Python, no graphics imports: a renderer reads this model and registers a
listener (:meth:`World.add_listener`) to learn what changed. The model keeps
its own copies of everything the link hands over, so a later link update never
mutates a value a renderer is holding.
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from typing import Any, Callable, Deque, Dict, List, Optional, Set, Tuple

from reborn_protocol.link3d import (CameraSelected, Connected, ControlObject, Disconnected, FieldOfView,
                                    GhostCreated, GhostDeleted, GhostUpdated, LoginStep, Rejected, RemoteCommand,
                                    TerrainChunkReceived, TextChannelMessage)
from reborn_protocol.link3d.objects import (CameraState, GameObjectState, SkyState, SunState, TerrainBlockState,
                                            WaterBlockState)
from reborn_protocol.link3d.terrain import HEIGHT_UNITS_PER_METRE, TerrainChunk

from . import sanitize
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
            self.position = sanitize.checked_vec3(obj.position, self.position, sanitize.POSITION_LIMIT)
            self.axis = sanitize.checked_vec3(obj.axis, self.axis, 1.0)
            self.angle = sanitize.checked_angle(obj.angle, self.angle)
            self.scale = sanitize.checked_vec3(obj.scale, self.scale, sanitize.SCALE_LIMIT)
            self.nickname = clean_text(obj.nickname, sanitize.NAME_MAX)
            self.nick_color = sanitize.checked_colour(obj.nick_color, self.nick_color)
            self.chat = clean_text(obj.chat, sanitize.CHAT_MAX)
            self.flags = int(obj.flags) & 0xFFFFFFFF
        else:
            self.raw_bit_length = bit_length


class Terrain:
    """256 x 256 squares in 16 x 16 chunks of 16 x 16 squares."""

    def __init__(self) -> None:
        self.present = False          # a TerrainBlock ghost exists
        self.name = ""
        self.square_size = 0          # metres per square (0 until the block says)
        self.chunks: Dict[Tuple[int, int], TerrainChunk] = {}
        self.dirty: Set[Tuple[int, int]] = set()

    @property
    def chunk_count(self) -> int:
        return len(self.chunks)

    @property
    def origin(self) -> Tuple[float, float]:
        """World x, y of square (0, 0): the grid is centred on the origin."""
        return (-128.0 * self.square_size, -128.0 * self.square_size)

    def set_chunk(self, x: int, y: int, chunk: TerrainChunk) -> None:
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
        self._listeners: List[Callable[[WorldChange], None]] = []

    # -- listeners ------------------------------------------------------------

    def add_listener(self, fn: Callable[[WorldChange], None]) -> Callable[[], None]:
        """Call ``fn(WorldChange)`` after every change; returns a remover (idempotent)."""
        self._listeners.append(fn)

        def remove() -> None:
            if fn in self._listeners:
                self._listeners.remove(fn)
        return remove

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
        if cls in ("GameObject", "Camera") and st is not None:
            obj = self.objects.get(ev.index)
            if obj is None or obj.class_name != cls:
                obj = self.objects[ev.index] = WorldObject(ev.index, cls)
                created = True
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
            obj.raw_bit_length = ev.bit_length
            self._notify("object_created" if created else "object_updated", ev.index)

    def _apply_delete(self, index: int) -> None:
        cls = self.class_by_ghost.pop(index, "")
        self.objects.pop(index, None)
        self.water.pop(index, None)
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
