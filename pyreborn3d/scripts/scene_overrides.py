"""What the 3D scripts asked of the scene, as plain data, plus the pose math and every validator.

Pure Python, no graphics imports. The script proxies (:mod:`.proxies`) write here; the renderer
and the session read from here. Nothing a script writes reaches this store unvalidated: numbers
must be finite and are clamped (:mod:`pyreborn3d.sanitize` limits), strings are cleaned and capped,
the number of objects, free properties, stored bytes and writes per step are all bounded, and a
rejected write is counted, never raised.

Size accounting: every stored free property and shader source has a cost in estimated bytes
(:data:`PROP_COST` per property, :data:`ELEMENT_COST` per scalar or array element, plus the
characters of each string), and the store holds at most :data:`TOTAL_COST_MAX` of it, at most
:data:`MAX_FREE_PROPS` free properties per object and :data:`MAX_FREE_PROPS_TOTAL` in all, and at
most :data:`SHADER_TOTAL_MAX` characters of shader source.

Identity: an object override belongs to the world object it was written for. With
:attr:`SceneOverrides.identity` set (the script runtime sets it), a write or a read of an index
that now holds a different object drops the old entry first, so a reused ghost index never
inherits another object's pose or properties; :meth:`SceneOverrides.drop` forgets one entry.

Conventions (hosted-server-scripts.md section 1.1, verified against the scripts' own math):

* Z is up. ``position`` text is ``"x y z"``.
* ``eulerrotation`` text is ``"pitch roll yaw"`` in radians. Yaw 0 faces +Y and a positive yaw
  turns toward +X; a positive pitch looks DOWN. Forward is
  ``(sin(yaw) cos(pitch), cos(yaw) cos(pitch), -sin(pitch))``.
* Rotation matrix: ``E = Rz(-yaw) . Rx(-pitch) . Ry(-roll)`` in the usual right-handed
  (counter-clockwise positive) sense, so its columns are right, forward and up.
* Axis-angle values here use the ENGINE's sense of turning, the one ``Session3D.set_own_transform``
  sends (axis (0, 0, 1) with angle ``yaw``): engine ``(axis, a)`` is the right-handed rotation
  ``(axis, -a)``. :func:`euler_to_axis_angle` and :func:`axis_angle_to_euler` convert between the
  two forms in that sense.

Object rotation (every scene object that is not the Camera) is a DIFFERENT convention, defined in
exactly one place, :func:`object_euler_matrix`: a GameObject's ``eulerrotation`` ``"x y z"`` is the
right-handed ``Rz(z) . Rx(x) . Ry(y)``, so a positive ``z`` turns the object COUNTER-clockwise seen
from above and its rest-pose +Y goes to ``(-sin z, cos z)``. Evidence, all from the real 5.12:
``eulerrotation = "0 0 90"`` reads back forward ``(-0.894, -0.448, 0)`` and transform axis
``(0, 0, -1)`` at 116.62 degrees (2.0354 rad, 90 mod 2 pi, turned counter-clockwise); a forward of
``(1, 0, 0)`` reads back ``"0 0 -1.5708"`` (third-party/Graal_analysis/torque/conformance/results.tsv:92);
``"1 2 3"`` written equals ``Rz(3) Rx(1) Ry(2)`` right-handed (the read-back
``"2.3708 -1.2520 0.2457"`` is the same matrix as ``Rx Ry Rz``, results.tsv:6). Hosted scripts
rely on it: ``-G3D/Player`` writes ``"0 0 <pi - heading>"`` for a model whose face looks along -Y
at rest, and its own vertex shader rotates by that angle counter-clockwise. The Camera keeps the
``"pitch roll yaw"`` sense above (positive yaw turns clockwise); scripts drive the chase camera
with it, and its read-back echoes what was written (results.tsv:90).
"""
from __future__ import annotations

import hashlib
import math
import re
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple, Union

from .. import sanitize

Vec3 = Tuple[float, float, float]
Matrix = Tuple[Vec3, Vec3, Vec3]          # rows
Key = Union[int, str]                     # a ghost index, or "sky" / "sun"

# -- limits ----------------------------------------------------------------------------------------
MAX_OVERRIDDEN_OBJECTS = 4096
MAX_FREE_PROPS = 64                 # free script properties per object
MAX_FREE_PROPS_TOTAL = 8192         # free script properties across every override
PROP_NAME_MAX = 64
PROP_TEXT_MAX = 1024                # characters of one stored free-property string
PROP_LIST_MAX = 64                  # elements of one stored free-property array
SHADER_TEXT_MAX = 32 * 1024         # characters of one stored shader source
TOTAL_COST_MAX = 4 * 1024 * 1024    # estimated bytes held across every override (see above)
TOTAL_TEXT_MAX = TOTAL_COST_MAX     # the earlier name of the same cap
SHADER_TOTAL_MAX = 1024 * 1024      # characters of shader source held across every override
PROP_COST = 64                      # estimated bytes of one stored property (name, slot)
ELEMENT_COST = 32                   # estimated bytes of one stored scalar or array element
WRITES_PER_STEP = 4096              # accepted script writes per runtime step, all objects together
VEC_TEXT_SCAN = 256                 # characters of a vector string that are looked at
COLOUR_LIMIT = 1.0                  # colour components are clamped to [0, COLOUR_LIMIT]
FOG_LIMIT = 1.0e6                   # fog volume numbers (distance, heights)

#: Shader-source members: stored, never compiled or executed (the renderer is a core-profile
#: context and server GLSL must not run in it). A later stage maps known effects natively.
SHADER_MEMBERS = frozenset({"vertexshader", "pixelshader"})


# -- pose math -------------------------------------------------------------------------------------

def forward_from_euler(pitch: float, yaw: float) -> Vec3:
    cp = math.cos(pitch)
    return (math.sin(yaw) * cp, math.cos(yaw) * cp, -math.sin(pitch))


def euler_from_forward(forward: Sequence[float]) -> Tuple[float, float]:
    """(pitch, yaw) that look along ``forward`` (need not be unit length); (0, 0) for a zero vector."""
    fx, fy, fz = (float(c) for c in forward[:3])
    horizontal = math.hypot(fx, fy)
    if horizontal == 0.0 and fz == 0.0:
        return 0.0, 0.0
    pitch = -math.atan2(fz, horizontal)
    yaw = math.atan2(fx, fy) if horizontal > 0.0 else 0.0
    return pitch, yaw


def _rx(a: float) -> Matrix:
    c, s = math.cos(a), math.sin(a)
    return ((1.0, 0.0, 0.0), (0.0, c, -s), (0.0, s, c))


def _ry(a: float) -> Matrix:
    c, s = math.cos(a), math.sin(a)
    return ((c, 0.0, s), (0.0, 1.0, 0.0), (-s, 0.0, c))


def _rz(a: float) -> Matrix:
    c, s = math.cos(a), math.sin(a)
    return ((c, -s, 0.0), (s, c, 0.0), (0.0, 0.0, 1.0))


def _mul(a: Matrix, b: Matrix) -> Matrix:
    return tuple(tuple(sum(a[i][k] * b[k][j] for k in range(3)) for j in range(3))
                 for i in range(3))  # type: ignore[return-value]


def euler_matrix(pitch: float, roll: float, yaw: float) -> Matrix:
    """Rows of ``E``; its columns are right, forward and up."""
    return _mul(_mul(_rz(-yaw), _rx(-pitch)), _ry(-roll))


def _rodrigues(axis: Vec3, angle: float) -> Matrix:
    x, y, z = axis
    c, s = math.cos(angle), math.sin(angle)
    t = 1.0 - c
    return ((t * x * x + c, t * x * y - s * z, t * x * z + s * y),
            (t * x * y + s * z, t * y * y + c, t * y * z - s * x),
            (t * x * z - s * y, t * y * z + s * x, t * z * z + c))


def _matrix_axis_angle(m: Matrix) -> Tuple[Vec3, float]:
    """Right-handed axis-angle of a rotation matrix; ((0, 0, 1), 0) for the identity."""
    trace = m[0][0] + m[1][1] + m[2][2]
    cos_a = max(-1.0, min(1.0, (trace - 1.0) / 2.0))
    angle = math.acos(cos_a)
    if angle < 1e-9:
        return (0.0, 0.0, 1.0), 0.0
    if math.pi - angle < 1e-6:
        # sin ~ 0: the axis comes from the diagonal (largest component first)
        xx, yy, zz = (max(0.0, (m[i][i] + 1.0) / 2.0) for i in range(3))
        if xx >= yy and xx >= zz:
            x = math.sqrt(xx)
            axis = (x, m[0][1] / (2 * x), m[0][2] / (2 * x))
        elif yy >= zz:
            y = math.sqrt(yy)
            axis = (m[0][1] / (2 * y), y, m[1][2] / (2 * y))
        else:
            z = math.sqrt(zz)
            axis = (m[0][2] / (2 * z), m[1][2] / (2 * z), z)
    else:
        s = 2.0 * math.sin(angle)
        axis = ((m[2][1] - m[1][2]) / s, (m[0][2] - m[2][0]) / s, (m[1][0] - m[0][1]) / s)
    n = math.sqrt(sum(c * c for c in axis)) or 1.0
    return (axis[0] / n, axis[1] / n, axis[2] / n), angle


def euler_to_axis_angle(pitch: float, roll: float, yaw: float) -> Tuple[Vec3, float]:
    """The engine-sense axis-angle of an ``eulerrotation`` (see the module docstring)."""
    axis, angle = _matrix_axis_angle(euler_matrix(pitch, roll, yaw))
    return axis, -angle


def axis_angle_to_euler(axis: Sequence[float], angle: float) -> Vec3:
    """(pitch, roll, yaw) of an engine-sense axis-angle; identity for a zero or bad axis."""
    try:
        ax = [float(c) for c in axis[:3]]
        a = float(angle)
    except (TypeError, ValueError):
        return 0.0, 0.0, 0.0
    n = math.sqrt(sum(c * c for c in ax))
    if not (math.isfinite(n) and n > 0.0 and math.isfinite(a)):
        return 0.0, 0.0, 0.0
    m = _rodrigues((ax[0] / n, ax[1] / n, ax[2] / n), -a)
    fwd = (m[0][1], m[1][1], m[2][1])
    pitch = -math.asin(max(-1.0, min(1.0, fwd[2])))
    yaw = math.atan2(fwd[0], fwd[1]) if math.hypot(fwd[0], fwd[1]) > 1e-12 else 0.0
    rest = _mul(_mul(_rx(pitch), _rz(yaw)), m)      # = Ry(-roll)
    roll = math.atan2(rest[2][0], rest[0][0])
    return pitch, roll, yaw


def object_euler_matrix(x: float, y: float, z: float) -> Matrix:
    """Rows of a scene object's ``eulerrotation`` ``"x y z"``: the right-handed ``Rz(z) . Rx(x) . Ry(y)``
    (see "Object rotation" in the module docstring). It is the camera's :func:`euler_matrix` with every
    component negated, which is how the two conversions below reuse it."""
    return euler_matrix(-x, -y, -z)


def object_euler_to_axis_angle(x: float, y: float, z: float) -> Tuple[Vec3, float]:
    """The engine-sense axis-angle of a scene object's ``eulerrotation``: the one rotation the renderer
    draws it with and the link sends for it."""
    return euler_to_axis_angle(-x, -y, -z)


def axis_angle_to_object_euler(axis: Sequence[float], angle: float) -> Vec3:
    """A scene object's ``eulerrotation`` ``(x, y, z)`` for an engine-sense axis-angle (the inverse of
    :func:`object_euler_to_axis_angle`); identity for a zero or bad axis."""
    p, r, y = axis_angle_to_euler(axis, angle)
    return -p + 0.0, -r + 0.0, -y + 0.0


# -- text <-> numbers ------------------------------------------------------------------------------

def format_number(value: float) -> str:
    text = ("%.6f" % value).rstrip("0").rstrip(".")
    return "0" if text in ("-0", "") else text


def format_vec(values: Iterable[float]) -> str:
    return " ".join(format_number(v) for v in values)


def parse_numbers(value: Any, count: int) -> Optional[Tuple[float, ...]]:
    """``count`` finite numbers from a script value ("x y z", "x,y,z" or an array); None otherwise.

    Extra components are ignored. Only the first VEC_TEXT_SCAN characters of a string are read."""
    if isinstance(value, (list, tuple)):
        items: List[Any] = list(value[:count])
    elif isinstance(value, str):
        items = value[:VEC_TEXT_SCAN].replace(",", " ").split()[:count]
    else:
        return None
    if len(items) < count:
        return None
    out = []
    for item in items:
        try:
            v = float(item)
        except (TypeError, ValueError, OverflowError):
            return None
        if not math.isfinite(v):
            return None
        out.append(v)
    return tuple(out)


def to_bool(value: Any) -> Optional[bool]:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value) if math.isfinite(value) else None
    if isinstance(value, str):
        text = value.strip().lower()[:16]
        if text in ("true", "1"):
            return True
        if text in ("false", "0", ""):
            return False
        try:
            v = float(text)
        except ValueError:
            return None
        return bool(v) if math.isfinite(v) else None
    if value is None:
        return False
    return None


# -- validators: script value -> stored value, or None to reject -----------------------------------

def _vec(limit: float):
    def check(value: Any) -> Optional[Vec3]:
        nums = parse_numbers(value, 3)
        if nums is None:
            return None
        return tuple(sanitize.clamp(c, limit) for c in nums)  # type: ignore[return-value]
    return check


def _euler(value: Any) -> Optional[Vec3]:
    nums = parse_numbers(value, 3)
    if nums is None:
        return None
    return tuple(math.remainder(c, 2.0 * math.pi) for c in nums)  # type: ignore[return-value]


def _colour(value: Any) -> Optional[Tuple[float, float, float, float]]:
    nums = parse_numbers(value, 3)
    if nums is None:
        return None
    four = parse_numbers(value, 4)
    alpha = four[3] if four is not None else 1.0
    return tuple(min(max(c, 0.0), COLOUR_LIMIT) for c in (*nums, alpha))  # type: ignore[return-value]


def _direction(value: Any) -> Optional[Vec3]:
    nums = parse_numbers(value, 3)
    if nums is None:
        return None
    n = math.sqrt(sum(c * c for c in nums))
    if not (n > 1e-9 and math.isfinite(n)):
        return None
    return (nums[0] / n, nums[1] / n, nums[2] / n)


def _fog_volume(value: Any) -> Optional[Vec3]:
    nums = parse_numbers(value, 3)
    if nums is None:
        return None
    return tuple(sanitize.clamp(c, FOG_LIMIT) for c in nums)  # type: ignore[return-value]


def _distance(value: Any) -> Optional[float]:
    nums = parse_numbers([value] if not isinstance(value, (list, tuple, str)) else value, 1)
    if nums is None:
        return None
    return min(max(nums[0], 0.0), FOG_LIMIT)


def _shape(value: Any) -> Optional[str]:
    if not isinstance(value, str) or len(value) > 128:
        return None                     # a truncated name would name a different file
    name = sanitize.clean_text(value, 128).strip()
    if name == "":
        return ""
    return name if sanitize.usable_asset_name(name) else None


def _short_text(value: Any) -> Optional[str]:
    if isinstance(value, (list, tuple)) or (value is not None and not isinstance(value, (str, int, float))):
        return None
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return sanitize.clean_text(value if isinstance(value, str) else format_value(value),
                               sanitize.NAME_MAX)


def shader_source_text(value: str, limit: int = SHADER_TEXT_MAX) -> str:
    """Shader source as stored: line structure kept (``\\r\\n`` and ``\\r`` become ``\\n``; ``\\n``
    and ``\\t`` stay, so a ``//`` comment ends at its line), every other control character
    dropped, non-ASCII replaced by ``?``, at most ``limit`` characters."""
    text = value[:limit * 2].replace("\r\n", "\n").replace("\r", "\n")
    text = _NON_ASCII.sub("?", text)
    return _SHADER_CONTROL.sub("", text)[:limit]


_NON_ASCII = re.compile(r"[^\x00-\x7f]")
_SHADER_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")


def shader_hash(text: str) -> str:
    """A stable content key for a stored shader source (equal text, equal key)."""
    return hashlib.sha256(text.encode("ascii", "replace")).hexdigest()[:32]


_NUMBER = re.compile(r"(?<![A-Za-z_0-9.])[-+]?(?:\d+\.\d*|\.\d+|\d+)(?:[eE][-+]?\d+)?")


def shader_shape_hash(text: str) -> str:
    """The same key with every numeric literal replaced by one placeholder: two sources that
    differ only in baked-in numbers (the hosted server writes the sun's direction and colour into
    its pixel shader as constants every tick) share it."""
    return shader_hash(_NUMBER.sub("#", text))


def _shader_text(value: Any) -> Optional[str]:
    if not isinstance(value, str):
        return None if value is not None else ""
    return shader_source_text(value)


def format_value(value: Any) -> str:
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, (int, float)):
        return format_number(float(value))
    return "" if value is None else str(value)


def free_value(value: Any) -> Tuple[bool, Any]:
    """(accepted, stored) for a free script property: scalars and flat arrays of scalars only."""
    if value is None:
        return True, None
    if isinstance(value, bool):
        return True, value
    if isinstance(value, (int, float)):
        v = float(value)
        return (True, v) if math.isfinite(v) else (False, None)
    if isinstance(value, str):
        return True, sanitize.clean_text(value, PROP_TEXT_MAX)
    if isinstance(value, (list, tuple)):
        out: List[Any] = []
        for item in value[:PROP_LIST_MAX]:
            ok, stored = free_value(item) if not isinstance(item, (list, tuple)) else (False, None)
            if not ok:
                return False, None
            out.append(stored)
        return True, out
    return False, None          # objects (script objects, proxies) are never stored on the scene


def _value_cost(value: Any) -> int:
    """Estimated bytes of one stored value (see the module docstring)."""
    if isinstance(value, str):
        return ELEMENT_COST + len(value)
    if isinstance(value, list):
        return ELEMENT_COST + sum(_value_cost(v) for v in value)
    return ELEMENT_COST


def _entry_cost(table: Dict[str, Any], key: str) -> int:
    return PROP_COST + _value_cost(table[key]) if key in table else 0


def _same_owner(a: Any, b: Any) -> bool:
    """Owners compare by their own ``__eq__`` (the runtime's ``ObjectIdentity``: same object,
    same generation)."""
    return a is b or (a is not None and a == b)


#: Object members with a typed field: member -> (field name, validator).
OBJECT_FIELDS = {
    "position": ("position", _vec(sanitize.POSITION_LIMIT)),
    "eulerrotation": ("euler", _euler),
    "scale": ("scale", _vec(sanitize.SCALE_LIMIT)),
    "shape": ("shape", _shape),
    "movetype": ("movetype", _short_text),
    "shadow": ("shadow", to_bool),
    "visible": ("visible", to_bool),
}

#: Sky and Sun members with a typed value: member -> validator.
SKY_FIELDS = {
    "fogcolor": _colour,
    "fogvolumecolor1": _colour, "fogvolumecolor2": _colour, "fogvolumecolor3": _colour,
    "fogvolume1": _fog_volume, "fogvolume2": _fog_volume, "fogvolume3": _fog_volume,
    "skysolidcolor": _colour,
    "useskytextures": to_bool,
    "visibledistance": _distance,
    "fogdistance": _distance,
}
SUN_FIELDS = {
    "direction": _direction,
    "color": _colour,
    "ambient": _colour,
}


# -- the store -------------------------------------------------------------------------------------

@dataclass
class ObjectOverride:
    """What scripts wrote to one scene object. ``None`` fields were never written (use the world's)."""

    position: Optional[Vec3] = None
    euler: Optional[Vec3] = None            # (pitch, roll, yaw), radians
    scale: Optional[Vec3] = None
    shape: Optional[str] = None
    visible: Optional[bool] = None
    movetype: Optional[str] = None
    shadow: Optional[bool] = None
    shaders: Dict[str, str] = field(default_factory=dict)   # stored only; see SHADER_MEMBERS
    #: Per shader member: :func:`shader_hash` of the text, and :func:`shader_shape_hash`.
    shader_hashes: Dict[str, str] = field(default_factory=dict)
    shader_shapes: Dict[str, str] = field(default_factory=dict)
    props: Dict[str, Any] = field(default_factory=dict)     # free script properties
    version: int = 0
    #: The world object this entry was written for (see the module docstring, "Identity").
    owner: Any = field(default=None, repr=False, compare=False)

    def axis_angle(self) -> Optional[Tuple[Vec3, float]]:
        """The override rotation as an engine-sense axis-angle, None when no rotation was written."""
        return None if self.euler is None else object_euler_to_axis_angle(*self.euler)


@dataclass
class EnvironmentOverride:
    """Sky or Sun values a script wrote (typed members) plus its free properties."""

    values: Dict[str, Any] = field(default_factory=dict)
    props: Dict[str, Any] = field(default_factory=dict)
    shaders: Dict[str, str] = field(default_factory=dict)
    shader_hashes: Dict[str, str] = field(default_factory=dict)
    shader_shapes: Dict[str, str] = field(default_factory=dict)
    version: int = 0


@dataclass
class OverrideStats:
    accepted: int = 0
    unchanged: int = 0          # accepted but equal to the stored value (no version bump)
    rejected: int = 0           # failed validation (non-finite, wrong shape, too long, ...)
    over_budget: int = 0        # dropped by the per-step or size caps
    unknown_reads: int = 0
    shader_writes: int = 0      # shader sources stored (never compiled)


class SceneOverrides:
    """All script-written scene state. ``version`` changes whenever anything here changes."""

    def __init__(self) -> None:
        self.objects: Dict[int, ObjectOverride] = {}
        self.sky = EnvironmentOverride()
        self.sun = EnvironmentOverride()
        self.version = 0
        self.stats = OverrideStats()
        self._writes_left = WRITES_PER_STEP
        self._cost_total = 0
        self._props_total = 0
        self._shader_total = 0
        self._last_unchanged = False     # set by _write_shader / _write_free
        #: ``identity(index)``: the object that holds ghost ``index`` now (None: no checking).
        self.identity: Optional[Callable[[int], Any]] = None

    @property
    def stored_cost(self) -> int:
        """Estimated bytes held (free properties and shader sources)."""
        return self._cost_total

    @property
    def stored_props(self) -> int:
        return self._props_total

    # -- bookkeeping --------------------------------------------------------------------------
    def begin_step(self) -> None:
        self._writes_left = WRITES_PER_STEP

    def _bump(self, target: Any) -> None:
        self.version += 1
        target.version = self.version

    def _admit(self) -> bool:
        if self._writes_left <= 0:
            self.stats.over_budget += 1
            return False
        self._writes_left -= 1
        return True

    def _store(self, table: Dict[str, Any], key: str, value: Any, shader: bool = False) -> bool:
        """Replace ``table[key]`` with ``value`` within the size budgets (module docstring)."""
        new_cost = PROP_COST + _value_cost(value)
        delta = new_cost - _entry_cost(table, key)
        new_prop = key not in table
        shader_delta = (len(value) - len(table.get(key, ""))) if shader else 0
        if (self._cost_total + delta > TOTAL_COST_MAX
                or (shader and self._shader_total + shader_delta > SHADER_TOTAL_MAX)
                or (not shader and new_prop and self._props_total >= MAX_FREE_PROPS_TOTAL)):
            self.stats.over_budget += 1
            return False
        self._cost_total += delta
        if shader:
            self._shader_total += shader_delta
        elif new_prop:
            self._props_total += 1
        table[key] = value
        return True

    def _release(self, ov: Any) -> None:
        """Give back what one entry's free properties and shader sources held."""
        for key in ov.shaders:
            self._cost_total -= _entry_cost(ov.shaders, key)
            self._shader_total -= len(ov.shaders[key])
        for key in ov.props:
            self._cost_total -= _entry_cost(ov.props, key)
        self._props_total -= len(ov.props)

    def _owner_matches(self, index: int, ov: ObjectOverride) -> bool:
        identity = self.identity
        return identity is None or _same_owner(ov.owner, identity(index))

    def object(self, index: int) -> Optional[ObjectOverride]:
        ov = self.objects.get(index)
        if ov is not None and not self._owner_matches(index, ov):
            self.drop(index)                    # the index holds a different object now
            return None
        return ov

    def drop(self, index: int) -> bool:
        """Forget what scripts wrote to ghost ``index``. True when there was an entry."""
        ov = self.objects.pop(index, None)
        if ov is None:
            return False
        self._release(ov)
        self.version += 1
        return True

    def prune(self, live: Iterable[int]) -> None:
        """Forget overrides of objects that left the world (or whose index holds another object)."""
        keep = set(live)
        gone = [i for i, ov in self.objects.items() if i not in keep or not self._owner_matches(i, ov)]
        for i in gone:
            self._release(self.objects.pop(i))
        if gone:
            self.version += 1

    # -- writes -------------------------------------------------------------------------------
    def write_object(self, index: int, member: str, value: Any) -> bool:
        """A script wrote ``member`` of scene object ``index``. True when stored (or unchanged)."""
        if not self._admit():
            return False
        member = member.lower()
        ov = self.object(index)                 # drops an entry left by an earlier object here
        if ov is None:
            if len(self.objects) >= MAX_OVERRIDDEN_OBJECTS:
                self.stats.over_budget += 1
                return False
            ov = ObjectOverride(owner=self.identity(index) if self.identity is not None else None)
        typed = OBJECT_FIELDS.get(member)
        if typed is not None:
            attr, check = typed
            stored = check(value)
            if stored is None:
                self.stats.rejected += 1
                return False
            if getattr(ov, attr) == stored:
                self.stats.unchanged += 1
                return True
            setattr(ov, attr, stored)
        elif member in SHADER_MEMBERS:
            if not self._write_shader(ov, member, value):
                return False
            if self._last_unchanged:
                return True
        else:
            if not self._write_free(ov.props, member, value):
                return False
            if self._last_unchanged:
                return True
        self.objects[index] = ov
        self.stats.accepted += 1
        self._bump(ov)
        return True

    def write_environment(self, which: str, member: str, value: Any) -> bool:
        """A script wrote ``member`` of the Sky (``which == "sky"``) or the Sun (``"sun"``)."""
        if not self._admit():
            return False
        member = member.lower()
        env = self.sky if which == "sky" else self.sun
        fields = SKY_FIELDS if which == "sky" else SUN_FIELDS
        check = fields.get(member)
        if check is not None:
            stored = check(value)
            if stored is None:
                self.stats.rejected += 1
                return False
            if env.values.get(member) == stored and member in env.values:
                self.stats.unchanged += 1
                return True
            env.values[member] = stored
        elif member in SHADER_MEMBERS:
            if not self._write_shader(env, member, value):
                return False
            if self._last_unchanged:
                return True
        else:
            if not self._write_free(env.props, member, value):
                return False
            if self._last_unchanged:
                return True
        self.stats.accepted += 1
        self._bump(env)
        return True

    def _write_shader(self, target: Any, member: str, value: Any) -> bool:
        """Store a shader source on ``target`` (an object or environment override). Identical
        text is "unchanged": no version bump and the same hash, so a script that rebuilds the
        same source every tick costs the renderer nothing."""
        self._last_unchanged = False
        table = target.shaders
        text = _shader_text(value)
        if text is None:
            self.stats.rejected += 1
            return False
        if table.get(member) == text and member in table:
            self.stats.unchanged += 1
            self._last_unchanged = True
            return True
        if not self._store(table, member, text, shader=True):
            return False
        target.shader_hashes[member] = shader_hash(text)
        target.shader_shapes[member] = shader_shape_hash(text)
        self.stats.shader_writes += 1
        return True

    def _write_free(self, table: Dict[str, Any], member: str, value: Any) -> bool:
        self._last_unchanged = False
        name = sanitize.clean_text(member, PROP_NAME_MAX)
        if not name or name != member:
            self.stats.rejected += 1
            return False
        ok, stored = free_value(value)
        if not ok:
            self.stats.rejected += 1
            return False
        if name in table and table[name] == stored:
            self.stats.unchanged += 1
            self._last_unchanged = True
            return True
        if name not in table and len(table) >= MAX_FREE_PROPS:
            self.stats.over_budget += 1
            return False
        return self._store(table, name, stored)


# -- the camera ------------------------------------------------------------------------------------

@dataclass
class CameraPose:
    """The pose scripts put the camera at (committed by ``updatePosition()``)."""

    position: Vec3
    pitch: float
    yaw: float
    roll: float = 0.0
    mode: str = ""
    version: int = 0

    @property
    def forward(self) -> Vec3:
        return forward_from_euler(self.pitch, self.yaw)

    def axis_angle(self) -> Tuple[Vec3, float]:
        """Engine-sense axis-angle, for ``Link3D.set_camera_transform``."""
        return euler_to_axis_angle(self.pitch, self.roll, self.yaw)
