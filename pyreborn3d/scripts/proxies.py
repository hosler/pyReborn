"""Script-facing objects of the 3D world: scene objects, the camera, Sky, Sun, ServerConnection.

Each proxy is a ``GS2Object`` whose ``get``/``set`` read the world model and write
:class:`~.scene_overrides.SceneOverrides`, so the VM treats them like any other object. A proxy
reads back what a script wrote (the override) or, when nothing was written, the world's value.
Proxies are cached per world object, so ``a == b`` and ``r7 != temp.camera`` compare the way the
scripts expect. Unknown members read as the VM's unset value (None) and are counted.

Identity: a proxy belongs to the world object it was made for (the ``WorldObject`` instance; Sky
and Sun, which have none, to their index and class). When that object leaves the world, or its
ghost index is reused for a new object, the old proxy is detached: it reads the defaults, its
writes are refused, and the new object gets a new proxy. The runtime also drops the proxy and the
override on the world's delete and create notifications (:meth:`ScriptScene.forget`).

A ghost index reused for an object of the same class (the world model may keep the
``WorldObject`` instance) is a new identity too: the identity carries the index's create/delete
generation, counted from the world's notifications.

``MissionGroup`` is built once (keyed by the world and its object counts) and then patched one
member at a time by the world's create/delete notifications (:meth:`ScriptScene.note_world_change`),
so ghost churn never rebuilds it; every read hands out a copy of that cached list, so reading it
costs the same however often a script does it. Each read and each rebuild is charged
to the active execution budget (one instruction per :data:`MISSION_COST_DIVISOR` members).

Conventions (axes, units, euler order) are documented in :mod:`.scene_overrides`.
"""
from __future__ import annotations

import bisect
import math
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple

from reborn_protocol.gs2 import GS2Object, active_budget

from .. import sanitize
from .scene_overrides import (OBJECT_FIELDS, SHADER_MEMBERS, SKY_FIELDS, SUN_FIELDS, CameraPose,
                              SceneOverrides, axis_angle_to_euler, axis_angle_to_object_euler, euler_matrix,
                              format_number, format_value, format_vec, object_euler_matrix, parse_numbers)

Vec3 = Tuple[float, float, float]

#: Ghost classes that are members of ``MissionGroup``.
MISSION_CLASSES = ("GameObject", "Camera", "Sky", "Sun")
#: Members no script may write (the engine owns them).
READ_ONLY = frozenset({"name", "classname", "objecttype", "id", "forwardvector", "rightvector",
                       "upvector", "updateposition"})
CAMERA_MODE_MAX = 16
#: MissionGroup members per instruction charged to the active budget, per read and per rebuild.
MISSION_COST_DIVISOR = 4


def _format_colour(values: Any) -> str:
    return format_vec(values)


class ScriptScene:
    """The world as the scripts see it: proxies, ``MissionGroup``, the camera and its pose."""

    def __init__(self, world_source: Callable[[], Any], overrides: SceneOverrides) -> None:
        self._world_source = world_source
        self.overrides = overrides
        self._proxies: Dict[int, "SceneObjectProxy"] = {}
        self.server_connection = ServerConnectionProxy(self)
        #: The pose last committed by ``updatePosition()``; None until a script commits one.
        self.camera_pose: Optional[CameraPose] = None
        self.camera_mode = ""
        self.camera_commits = 0
        #: A script wrote position/rotation of the control object (``player`` or its proxy).
        self.control_written = False
        #: Bumped by the world's create/delete notifications (MissionGroup membership).
        self.world_version = 0
        #: Per ghost index: create/delete notifications seen (part of an object's identity).
        self._generation: Dict[int, int] = {}
        self._mission_key: Any = None
        self._mission: List["SceneObjectProxy"] = []
        self._mission_idx: List[int] = []
        self.mission_builds = 0
        self.mission_reads = 0
        overrides.identity = self.identity_of

    @property
    def world(self) -> Any:
        return self._world_source()

    @property
    def connected(self) -> bool:
        """The engine has a ``ServerConnection``: the link is up (or a world is being simulated)."""
        world = self.world
        return world is not None and bool(getattr(world, "connected", False))

    @property
    def mission_loaded(self) -> bool:
        world = self.world
        return self.connected and bool(getattr(world, "class_by_ghost", None))

    def class_of(self, index: int) -> str:
        world = self.world
        if world is None:
            return ""
        return world.class_by_ghost.get(index, "") or getattr(world.objects.get(index), "class_name", "")

    def identity_of(self, index: Any) -> Optional["ObjectIdentity"]:
        """The identity of whatever holds ghost ``index`` now (None when nothing does): the
        ``WorldObject`` instance (the world itself and the class for a ghost tracked by class
        only, Sky and Sun) plus the index's create/delete generation, so a new ghost on the same
        index is a new identity even when the world reuses the instance for the same class."""
        world = self.world
        if world is None:
            return None
        obj = world.objects.get(index)
        gen = self._generation.get(index, 0)
        if obj is not None:
            return ObjectIdentity(obj, gen, index)
        cls = world.class_by_ghost.get(index)
        return None if cls is None else ObjectIdentity(world, gen, (index, cls))

    def proxy(self, index: int) -> Optional["SceneObjectProxy"]:
        cls = self.class_of(index)
        if cls not in MISSION_CLASSES:
            return None
        current = self._proxies.get(index)
        if current is not None and current.class_name == cls and current.attached:
            return current
        if cls == "Camera":
            proxy: SceneObjectProxy = CameraProxy(self, index)
        elif cls == "Sky":
            proxy = EnvironmentProxy(self, index, "sky", "Sky", SKY_FIELDS)
        elif cls == "Sun":
            proxy = EnvironmentProxy(self, index, "sun", "Sun", SUN_FIELDS)
        else:
            proxy = SceneObjectProxy(self, index, cls)
        self._proxies[index] = proxy
        return proxy

    def note_world_change(self, kind: str, key: Any = None) -> None:
        """A world notification (``World.add_listener``): a deleted or newly created object loses
        its proxy and its override at once, before any script can see the index again, and the
        cached ``MissionGroup`` is patched in place (one member, not a rebuild)."""
        if kind in ("object_created", "object_deleted"):
            if isinstance(key, int):
                self._generation[key] = self._generation.get(key, 0) + 1
            self.forget(key)
            self.world_version += 1
            if isinstance(key, int):
                self._patch_mission(key, created=kind == "object_created")
        elif kind in ("sky", "sun"):
            self.world_version += 1

    def _mission_key_now(self) -> Any:
        world = self.world
        if world is None:
            return None
        return (id(world), len(world.objects), len(world.class_by_ghost))

    def _patch_mission(self, index: int, created: bool) -> None:
        if self._mission_key is None:
            return
        world = self.world
        if world is None or self._mission_key[0] != id(world):
            self._mission_key = None
            return
        at = bisect.bisect_left(self._mission_idx, index)
        if at < len(self._mission_idx) and self._mission_idx[at] == index:
            del self._mission_idx[at]
            del self._mission[at]
        if created:
            proxy = self.proxy(index)
            if proxy is not None:
                self._mission_idx.insert(at, index)
                self._mission.insert(at, proxy)
        self._mission_key = self._mission_key_now()

    def forget(self, index: Any) -> None:
        if isinstance(index, int):
            self._proxies.pop(index, None)
            self.overrides.drop(index)

    def mission_group(self) -> List["SceneObjectProxy"]:
        """The members of ``MissionGroup`` in ghost order (a fresh copy of the cached list)."""
        world = self.world
        if world is None:
            return []
        key = self._mission_key_now()
        budget = active_budget()
        if key != self._mission_key:
            indices = sorted(set(world.class_by_ghost) | set(world.objects))
            if budget is not None:
                budget.charge(1 + len(indices) // MISSION_COST_DIVISOR)
            out, out_idx = [], []
            for index in indices:
                proxy = self.proxy(index)
                if proxy is not None:
                    out.append(proxy)
                    out_idx.append(index)
            self._mission = out
            self._mission_idx = out_idx
            self._mission_key = key
            self.mission_builds += 1
        self.mission_reads += 1
        if budget is not None:
            budget.charge(1 + len(self._mission) // MISSION_COST_DIVISOR)
        return list(self._mission)

    def camera(self) -> Optional["CameraProxy"]:
        """``ServerConnection.camera``: the Camera the server selected, else a Camera control object."""
        world = self.world
        if world is None:
            return None
        for index in (getattr(world, "camera_index", -1), getattr(world, "control_index", -1)):
            if index is not None and index >= 0 and self.class_of(index) == "Camera":
                proxy = self.proxy(index)
                if isinstance(proxy, CameraProxy):
                    return proxy
        return None

    def control(self) -> Optional["SceneObjectProxy"]:
        world = self.world
        index = getattr(world, "control_index", -1) if world is not None else -1
        return self.proxy(index) if index is not None and index >= 0 else None

    def prune(self) -> None:
        world = self.world
        live = set(world.objects) | set(world.class_by_ghost) if world is not None else set()
        for index in [i for i, p in self._proxies.items() if i not in live or not p.attached]:
            del self._proxies[index]
        self.overrides.prune(live)

    def count_unknown(self) -> None:
        self.overrides.stats.unknown_reads += 1

    def commit_camera(self, pose: CameraPose) -> None:
        self.camera_commits += 1
        pose.version = self.camera_commits
        pose.mode = self.camera_mode
        self.camera_pose = pose


class ObjectIdentity:
    """Who holds a ghost index: an object (compared by identity, held so its id is never reused),
    the index's create/delete generation and a key. Equal only to the same three."""

    __slots__ = ("obj", "gen", "key")

    def __init__(self, obj: Any, gen: int, key: Any) -> None:
        self.obj = obj
        self.gen = gen
        self.key = key

    def __eq__(self, other: object) -> bool:
        return (isinstance(other, ObjectIdentity) and other.obj is self.obj
                and other.gen == self.gen and other.key == self.key)

    def __hash__(self) -> int:
        return hash((id(self.obj), self.gen, self.key))

    def __repr__(self) -> str:
        return "<ObjectIdentity %r gen %d>" % (self.key, self.gen)


class _Proxy(GS2Object):
    """Common behaviour: no enumerable members, ``copyfrom`` is a no-op (engine-owned objects)."""

    def __init__(self, scene: ScriptScene, label: str) -> None:
        super().__init__(name=label)
        self.scene = scene

    def keys(self) -> Iterator[str]:
        return iter(())

    def copy_from(self, source: Any) -> None:
        return None

    def clear(self) -> None:
        return None

    def __len__(self) -> int:
        return 0

    def __repr__(self) -> str:
        return "<%s %s>" % (type(self).__name__, self.name)


class SceneObjectProxy(_Proxy):
    """A GameObject (and the base of the Camera, Sky and Sun proxies)."""

    def __init__(self, scene: ScriptScene, index: int, class_name: str) -> None:
        super().__init__(scene, "%s:%d" % (class_name, index))
        self.index = index
        self.class_name = class_name
        #: The world object this proxy was made for (see the module docstring, "Identity").
        self.identity = scene.identity_of(index)

    @property
    def attached(self) -> bool:
        """The object this proxy was made for still holds its ghost index."""
        identity = self.identity
        return identity is not None and identity == self.scene.identity_of(self.index)

    # -- world values ----------------------------------------------------------------------------
    @property
    def obj(self) -> Any:
        world = self.scene.world
        if world is None or not self.attached:
            return None
        return world.objects.get(self.index)

    @property
    def override(self):
        return self.scene.overrides.object(self.index) if self.attached else None

    def object_name(self) -> str:
        obj = self.obj
        return sanitize.clean_text(getattr(obj, "name", ""), sanitize.NAME_MAX) if obj is not None else ""

    def current_position(self) -> Vec3:
        ov = self.override
        if ov is not None and ov.position is not None:
            return ov.position
        obj = self.obj
        return tuple(getattr(obj, "position", (0.0, 0.0, 0.0)))  # type: ignore[return-value]

    def current_euler(self) -> Vec3:
        ov = self.override
        if ov is not None and ov.euler is not None:
            return ov.euler
        obj = self.obj
        if obj is None:
            return (0.0, 0.0, 0.0)
        return axis_angle_to_object_euler(obj.axis, obj.angle)

    def current_scale(self) -> Vec3:
        ov = self.override
        if ov is not None and ov.scale is not None:
            return ov.scale
        scale = tuple(getattr(self.obj, "scale", (0.0, 0.0, 0.0)))
        return (1.0, 1.0, 1.0) if scale == (0.0, 0.0, 0.0) else scale  # type: ignore[return-value]

    # -- GS2Object surface -----------------------------------------------------------------------
    def has(self, key: str) -> bool:
        key = key.lower()
        if key in OBJECT_FIELDS or key in SHADER_MEMBERS or key in READ_ONLY:
            return True
        ov = self.override
        return ov is not None and key in ov.props

    def get(self, key: str) -> Any:
        key = key.lower()
        value = self._get(key)
        if value is _UNKNOWN:
            self.scene.count_unknown()
            return None
        return value

    def _get(self, key: str) -> Any:
        ov = self.override
        if key == "name":
            return self.object_name()
        if key in ("classname", "objecttype"):
            return self.class_name
        if key == "id":
            return float(self.index)
        if key == "position":
            return format_vec(self.current_position())
        if key == "eulerrotation":
            return format_vec(self.current_euler())
        if key == "scale":
            return format_vec(self.current_scale())
        if key == "forwardvector":
            m = object_euler_matrix(*self.current_euler())
            return format_vec((m[0][1], m[1][1], m[2][1]))
        if key == "shape":
            if ov is not None and ov.shape is not None:
                return ov.shape
            return sanitize.clean_text(getattr(self.obj, "shape", ""), sanitize.NAME_MAX)
        if key in ("movetype", "shadow", "visible"):
            attr = OBJECT_FIELDS[key][0]
            stored = getattr(ov, attr) if ov is not None else None
            if stored is None:
                return "" if key == "movetype" else True
            return stored
        if key in SHADER_MEMBERS:
            return ov.shaders.get(key, "") if ov is not None else ""
        if ov is not None and key in ov.props:
            return ov.props[key]
        return _UNKNOWN

    def set(self, key: str, value: Any) -> None:
        key = key.lower()
        if key in READ_ONLY or not self.attached:
            self.scene.overrides.stats.rejected += 1
            return
        if self.scene.overrides.write_object(self.index, key, value):
            world = self.scene.world
            if (key in ("position", "eulerrotation") and world is not None
                    and self.index == getattr(world, "control_index", -1)):
                self.scene.control_written = True


class CameraProxy(SceneObjectProxy):
    """The control Camera: ``cameramode``, ``position``, ``eulerrotation``, ``forwardVector``,
    ``updatePosition()``. Position and rotation writes go to a pending pose that
    ``updatePosition()`` commits; they read back at once."""

    def __init__(self, scene: ScriptScene, index: int) -> None:
        super().__init__(scene, index, "Camera")
        self._pending: Optional[Tuple[Vec3, Vec3]] = None     # (position, (pitch, roll, yaw))
        self._update = self.update_position                    # one bound callable, stable identity

    def _pose(self) -> Tuple[Vec3, Vec3]:
        if self._pending is None:
            committed = self.scene.camera_pose
            if committed is not None:
                self._pending = (committed.position, (committed.pitch, committed.roll, committed.yaw))
            else:
                obj = self.obj
                position = tuple(getattr(obj, "position", (0.0, 0.0, 0.0)))
                euler = (axis_angle_to_euler(obj.axis, obj.angle) if obj is not None
                         else (0.0, 0.0, 0.0))
                self._pending = (position, euler)  # type: ignore[assignment]
        return self._pending  # type: ignore[return-value]

    def has(self, key: str) -> bool:
        return key.lower() == "cameramode" or super().has(key)

    def _get(self, key: str) -> Any:
        if key == "cameramode":
            return self.scene.camera_mode
        if key == "position":
            return format_vec(self._pose()[0])
        if key == "eulerrotation":
            return format_vec(self._pose()[1])
        if key in ("forwardvector", "rightvector", "upvector"):
            p, r, y = self._pose()[1]
            m = euler_matrix(p, r, y)
            col = {"rightvector": 0, "forwardvector": 1, "upvector": 2}[key]
            return format_vec((m[0][col], m[1][col], m[2][col]))
        if key == "updateposition":
            return self._update
        return super()._get(key)

    def set(self, key: str, value: Any) -> None:
        key = key.lower()
        stats = self.scene.overrides.stats
        if not self.attached:
            stats.rejected += 1
            return
        if key == "cameramode":
            mode = sanitize.clean_text(value if isinstance(value, str) else format_value(value),
                                       CAMERA_MODE_MAX).strip().lower()
            self.scene.camera_mode = mode
            stats.accepted += 1
            return
        if key == "position":
            nums = parse_numbers(value, 3)
            if nums is None:
                stats.rejected += 1
                return
            pos = tuple(sanitize.clamp(c, sanitize.POSITION_LIMIT) for c in nums)
            self._pending = (pos, self._pose()[1])  # type: ignore[assignment]
            stats.accepted += 1
            return
        if key == "eulerrotation":
            nums = parse_numbers(value, 3)
            if nums is None:
                stats.rejected += 1
                return
            euler = tuple(math.remainder(c, 2.0 * math.pi) for c in nums)
            self._pending = (self._pose()[0], euler)  # type: ignore[assignment]
            stats.accepted += 1
            return
        super().set(key, value)

    def update_position(self, *args: Any) -> float:
        """``camera.updatePosition()``: commit the pending pose as the camera pose."""
        if not self.attached:
            self.scene.overrides.stats.rejected += 1
            return 0.0
        position, (pitch, roll, yaw) = self._pose()
        self.scene.commit_camera(CameraPose(position=position, pitch=pitch, yaw=yaw, roll=roll))
        return 0.0


class EnvironmentProxy(SceneObjectProxy):
    """The Sky or the Sun: typed members (fog and colours, sun direction/colour/ambient) and free
    properties, all written as overrides. Shader members are stored like on any object."""

    def __init__(self, scene: ScriptScene, index: int, which: str, default_name: str,
                 fields: Dict[str, Any]) -> None:
        super().__init__(scene, index, default_name)
        self.which = which
        self.default_name = default_name
        self.fields = fields

    @property
    def env(self):
        return self.scene.overrides.sky if self.which == "sky" else self.scene.overrides.sun

    @property
    def state(self) -> Any:
        world = self.scene.world
        return getattr(world, self.which, None) if world is not None else None

    def object_name(self) -> str:
        state = self.state
        name = sanitize.clean_text(getattr(state, "name", "") or "", sanitize.NAME_MAX)
        return name or self.default_name

    def has(self, key: str) -> bool:
        key = key.lower()
        return (key in self.fields or key in SHADER_MEMBERS or key in READ_ONLY
                or key in self.env.props)

    def _world_value(self, key: str) -> Any:
        state = self.state
        if state is None:
            return None
        if self.which == "sun":
            source = {"direction": "direction", "color": "color", "ambient": "ambient"}.get(key)
        else:
            source = {"fogcolor": "fog_color", "skysolidcolor": "solid_color",
                      "visibledistance": "visible_distance"}.get(key)
        return getattr(state, source, None) if source else None

    def _get(self, key: str) -> Any:
        env = self.env
        if key == "name":
            return self.object_name()
        if key in ("classname", "objecttype"):
            return self.class_name
        if key == "id":
            return float(self.index)
        if key in self.fields:
            value = env.values.get(key)
            if value is None:
                value = self._world_value(key)
            if value is None:
                return ""
            if isinstance(value, bool):
                return value
            if isinstance(value, (int, float)):
                return format_number(float(value))
            return _format_colour(value)
        if key in SHADER_MEMBERS:
            return env.shaders.get(key, "")
        if key in env.props:
            return env.props[key]
        return _UNKNOWN

    def set(self, key: str, value: Any) -> None:
        key = key.lower()
        if key in READ_ONLY or not self.attached:
            self.scene.overrides.stats.rejected += 1
            return
        self.scene.overrides.write_environment(self.which, key, value)


class ServerConnectionProxy(_Proxy):
    """``ServerConnection``: ``camera`` is the Camera the server assigned (None until there is one)."""

    def __init__(self, scene: ScriptScene) -> None:
        super().__init__(scene, "ServerConnection")

    def has(self, key: str) -> bool:
        return key.lower() in ("camera", "controlobject")

    def get(self, key: str) -> Any:
        key = key.lower()
        if key == "camera":
            return self.scene.camera()
        if key == "controlobject":
            return self.scene.control()
        self.scene.count_unknown()
        return None

    def set(self, key: str, value: Any) -> None:
        self.scene.overrides.stats.rejected += 1


class PlayerProxy3D(_Proxy):
    """``player`` in 3D: ``camera``, and the control object's scene members; any other member is
    the 2D player object's (flags, account, ...)."""

    _SCENE_KEYS = frozenset(OBJECT_FIELDS) | {"eulerrotation", "forwardvector", "name"}

    def __init__(self, scene: ScriptScene, fallback: Callable[[], Any]) -> None:
        super().__init__(scene, "player")
        self._fallback = fallback

    def has(self, key: str) -> bool:
        key = key.lower()
        if key == "camera" or key in self._SCENE_KEYS:
            return True
        fb = self._fallback()
        return bool(fb is not None and fb.has(key))

    def get(self, key: str) -> Any:
        key = key.lower()
        if key == "camera":
            return self.scene.camera()
        control = self.scene.control()
        if control is not None and key in self._SCENE_KEYS:
            return control.get(key)
        fb = self._fallback()
        return fb.get(key) if fb is not None else None

    def set(self, key: str, value: Any) -> None:
        key = key.lower()
        control = self.scene.control()
        if control is not None and key in self._SCENE_KEYS:
            control.set(key, value)
            return
        fb = self._fallback()
        if fb is not None:
            fb.set(key, value)


class _Unknown:
    __slots__ = ()


_UNKNOWN = _Unknown()
