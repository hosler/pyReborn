"""The Torque ``.dts`` static shape reader (versions 19 to 24, default pose, highest drawn detail).

Ported from third-party/graal-client-repro/common/cpp/graal3dengine/render/read_dts.cpp
(Apache-2.0, see NOTICE and LICENSES/Apache-2.0.txt), read as a specification only; this is a
Python rewrite with hostile-input limits added. Not read: versions outside 19 to 24, decal meshes,
animation (sequences are stepped over, the node chain's default rotations and translations place
each mesh). Skin meshes use their initial vertices; sorted meshes draw as standard ones; a primitive
flagged "no material" is not drawn.

File layout: a version word, then one block holding three streams (32-bit, 16-bit and 8-bit values)
read side by side with a guard value checked across all three after each section; then the
sequences and the material list. Output is the same :class:`Shape3D` the ``.3ds`` reader makes.
"""
from __future__ import annotations

import math
import struct
import time
from dataclasses import dataclass, field
from typing import List, Optional, Tuple

import numpy as np

from .three_ds import (DEFAULT_COLOR, Material, PartBuilder, Shape3D, finish_bounds, vertex_normals,
                       MAX_FILE_BYTES, MAX_MESH_VERTICES, MAX_TOTAL_FACES, MAX_TOTAL_VERTICES,
                       DEFAULT_TIME_LIMIT_S, MAX_MATERIALS, MAX_COORD)

MIN_VERSION, MAX_VERSION = 19, 24
MAX_COUNT = 1 << 20              # any one table's entries
MAX_MESHES = 4096
MAX_NODES = 4096
MAX_NAME_BYTES = 255

MESH_STANDARD, MESH_SKIN, MESH_DECAL, MESH_SORTED, MESH_NULL = 0, 1, 2, 3, 4
PRIM_STRIP = 1 << 30
PRIM_FAN = 2 << 30
PRIM_TYPE_MASK = 3 << 30
PRIM_NO_MATERIAL = 1 << 28
PRIM_MATERIAL_MASK = ~(PRIM_TYPE_MASK | (1 << 29) | PRIM_NO_MATERIAL) & 0xFFFFFFFF


class DtsError(ValueError):
    """The file is malformed, unsupported or over a limit."""


class _Streams:
    """The shape block's three streams, each a window into the file."""

    def __init__(self, data: bytes, block: int, words: int, start16: int, start8: int) -> None:
        self.d = data
        self.at32, self.end32 = block, block + start16 * 4
        self.at16, self.end16 = self.end32, block + start8 * 4
        self.at8, self.end8 = self.end16, block + words * 4
        self.guard = 0

    def s32(self) -> int:
        if self.end32 - self.at32 < 4:
            raise DtsError("the 32-bit stream runs out")
        v = struct.unpack_from("<i", self.d, self.at32)[0]
        self.at32 += 4
        return v

    def f32(self) -> float:
        if self.end32 - self.at32 < 4:
            raise DtsError("the 32-bit stream runs out")
        v = struct.unpack_from("<f", self.d, self.at32)[0]
        self.at32 += 4
        return v if math.isfinite(v) else 0.0

    def arr32(self, count: int, dtype: str) -> np.ndarray:
        if count < 0 or count * 4 > self.end32 - self.at32:
            raise DtsError("the 32-bit stream runs out")
        out = np.frombuffer(self.d, dtype=dtype, count=count, offset=self.at32)
        self.at32 += count * 4
        return out

    def skip32(self, words: int) -> None:
        if words < 0 or words * 4 > self.end32 - self.at32:
            raise DtsError("the 32-bit stream runs out")
        self.at32 += words * 4

    def s16(self) -> int:
        if self.end16 - self.at16 < 2:
            raise DtsError("the 16-bit stream runs out")
        v = struct.unpack_from("<h", self.d, self.at16)[0]
        self.at16 += 2
        return v

    def arr16(self, count: int, dtype: str) -> np.ndarray:
        if count < 0 or count * 2 > self.end16 - self.at16:
            raise DtsError("the 16-bit stream runs out")
        out = np.frombuffer(self.d, dtype=dtype, count=count, offset=self.at16)
        self.at16 += count * 2
        return out

    def skip16(self, n: int) -> None:
        if n < 0 or n * 2 > self.end16 - self.at16:
            raise DtsError("the 16-bit stream runs out")
        self.at16 += n * 2

    def u8(self) -> int:
        if self.at8 >= self.end8:
            raise DtsError("the 8-bit stream runs out")
        v = self.d[self.at8]
        self.at8 += 1
        return v

    def skip8(self, n: int) -> None:
        if n < 0 or n > self.end8 - self.at8:
            raise DtsError("the 8-bit stream runs out")
        self.at8 += n

    def check_guard(self) -> None:
        a, b, c = self.s32() & 0xFFFFFFFF, self.s16() & 0xFFFF, self.u8()
        if a != self.guard or b != self.guard & 0xFFFF or c != self.guard & 0xFF:
            raise DtsError("guard %d does not match" % self.guard)
        self.guard += 1

    def count(self, value: int, what: str) -> int:
        if value < 0 or value > MAX_COUNT:
            raise DtsError("bad %s count" % what)
        return value

    def point(self) -> Tuple[float, float, float]:
        return self.f32(), self.f32(), self.f32()

    def translation(self) -> Tuple[float, float, float]:
        p = self.point()
        if max(abs(p[0]), abs(p[1]), abs(p[2])) > MAX_COORD:
            raise DtsError("absurd node translation")
        return p


def _quat_matrix(raw: Tuple[int, int, int, int], translation: Tuple[float, float, float]) -> np.ndarray:
    """Torque's 16-bit quaternion (it keeps the conjugate of the usual form) with a translation."""
    x, y, z, w = (float(v) for v in raw)
    length = math.sqrt(x * x + y * y + z * z + w * w)
    if not length > 0:
        x = y = z = 0.0
        w = 1.0
    else:
        x, y, z, w = -x / length, -y / length, -z / length, w / length
    m = np.identity(4)
    m[0, :3] = [1 - 2 * (y * y + z * z), 2 * (x * y - z * w), 2 * (x * z + y * w)]
    m[1, :3] = [2 * (x * y + z * w), 1 - 2 * (x * x + z * z), 2 * (y * z - x * w)]
    m[2, :3] = [2 * (x * z - y * w), 2 * (y * z + x * w), 1 - 2 * (x * x + y * y)]
    m[:3, 3] = translation
    return m


@dataclass
class _Raw:
    present: bool = False
    mtype: int = MESH_NULL
    verts: np.ndarray = field(default_factory=lambda: np.zeros((0, 3), dtype=np.float32))
    tverts: np.ndarray = field(default_factory=lambda: np.zeros((0, 2), dtype=np.float32))
    prims: np.ndarray = field(default_factory=lambda: np.zeros((0, 3), dtype=np.uint32))   # start, count, mat
    indices: np.ndarray = field(default_factory=lambda: np.zeros(0, dtype=np.uint16))


def _read_mesh(a: _Streams, version: int, mtype: int, pool: List[_Raw], budget: dict) -> _Raw:
    m = _Raw(present=True, mtype=mtype)
    a.check_guard()
    a.s32()                    # frames
    a.s32()                    # material frames
    parent = a.s32()
    a.skip32(6 + 3 + 1)        # bounds, centre, radius
    if parent >= len(pool) or parent < -1:
        raise DtsError("a mesh names a parent that is not before it")
    p = pool[parent] if parent >= 0 else None
    if p is not None and not p.present:
        raise DtsError("a mesh's parent is a null mesh")
    nv = a.count(a.s32(), "vertex")
    if nv > MAX_MESH_VERTICES:
        raise DtsError("too many vertices in a mesh")
    budget["vertices"] += nv
    if budget["vertices"] > MAX_TOTAL_VERTICES:
        raise DtsError("too many vertices in total")
    if p is not None:
        m.verts = p.verts
    else:
        v = a.arr32(nv * 3, "<f4").reshape(nv, 3)
        if not np.isfinite(v).all() or (nv and float(np.abs(v).max()) > MAX_COORD):
            raise DtsError("non-finite or absurd vertex coordinate")
        m.verts = v
    nt = a.count(a.s32(), "texture coordinate")
    if p is not None:
        m.tverts = p.tverts
    else:
        t = a.arr32(nt * 2, "<f4").reshape(nt, 2)
        m.tverts = np.where(np.isfinite(t), t, 0.0).astype(np.float32)
    if p is None:
        a.skip32(nv * 3)       # normals
        if version > 21:
            a.skip8(nv)        # encoded normals
    npr = a.count(a.s32(), "primitive")
    se = a.arr16(npr * 2, "<u2").reshape(npr, 2).astype(np.uint32)
    mats = a.arr32(npr, "<u4").astype(np.uint32)
    m.prims = np.stack([se[:, 0], se[:, 1], mats], axis=1) if npr else m.prims
    ni = a.count(a.s32(), "index")
    m.indices = a.arr16(ni, "<u2")
    a.skip16(a.count(a.s32(), "merge index"))
    a.s32()                    # vertices per frame
    a.s32()                    # flags
    a.check_guard()
    if mtype == MESH_SKIN:
        niv = a.count(a.s32(), "skin vertex")
        if p is not None:
            m.verts = p.verts
        else:
            if niv > MAX_MESH_VERTICES:
                raise DtsError("too many skin vertices")
            v = a.arr32(niv * 3, "<f4").reshape(niv, 3)
            if not np.isfinite(v).all() or (niv and float(np.abs(v).max()) > MAX_COORD):
                raise DtsError("non-finite or absurd vertex coordinate")
            m.verts = v
            a.skip32(niv * 3)
            if version > 21:
                a.skip8(niv)
        nx = a.count(a.s32(), "skin transform")
        if p is None:
            a.skip32(nx * 16)
        nw = a.count(a.s32(), "skin weight")
        if p is None:
            a.skip32(nw * 3)
        nn = a.count(a.s32(), "skin node")
        if p is None:
            a.skip32(nn)
        a.check_guard()
    if mtype == MESH_SORTED:
        nc = a.count(a.s32(), "sorted cluster")
        a.skip32(nc * 8)
        for what in ("cluster start", "first vertex", "vertex count", "first texture vertex"):
            a.skip32(a.count(a.s32(), what))
        a.s32()                # always write depth
        a.check_guard()
    return m


def _triangles(raw: _Raw, num_materials: int, deadline: float) -> Tuple[np.ndarray, np.ndarray]:
    """(faces (n, 3) uint32, material index (n,) int64, -1 for none) from the primitives."""
    nv = len(raw.verts)
    idx = raw.indices.astype(np.int64)
    faces: List[np.ndarray] = []
    mats: List[np.ndarray] = []
    for k, (start, count, mat) in enumerate(raw.prims.tolist()):
        if not k & 0xFF and time.monotonic() > deadline:
            raise DtsError("parse time limit exceeded")
        if start + count > len(idx):
            continue
        mi = mat & PRIM_MATERIAL_MASK
        material = -1 if (mat & PRIM_NO_MATERIAL) or mi >= num_materials else mi
        ix = idx[start:start + count]
        kind = mat & PRIM_TYPE_MASK
        if kind == PRIM_STRIP:
            if count < 3:
                continue
            i = np.arange(count - 2)
            odd = (i & 1).astype(bool)
            tri = np.stack([np.where(odd, ix[i + 1], ix[i]), np.where(odd, ix[i], ix[i + 1]), ix[i + 2]], axis=1)
        elif kind == PRIM_FAN:
            if count < 3:
                continue
            i = np.arange(1, count - 1)
            tri = np.stack([np.full(len(i), ix[0]), ix[i], ix[i + 1]], axis=1)
        else:
            n = count // 3
            tri = ix[:n * 3].reshape(n, 3)
        if len(tri):
            faces.append(tri)
            mats.append(np.full(len(tri), material, dtype=np.int64))
    if not faces:
        return np.zeros((0, 3), dtype=np.uint32), np.zeros(0, dtype=np.int64)
    tri = np.concatenate(faces)
    mat = np.concatenate(mats)
    keep = ((tri < nv).all(axis=1) & (tri[:, 0] != tri[:, 1]) & (tri[:, 1] != tri[:, 2]) & (tri[:, 0] != tri[:, 2]))
    return tri[keep].astype(np.uint32), mat[keep]


def _add_mesh(shape: Shape3D, builder: PartBuilder, raw: _Raw, place: np.ndarray, budget: dict,
              deadline: float) -> None:
    faces, mats = _triangles(raw, len(shape.materials), deadline)
    if not len(faces):
        return
    budget["faces"] += len(faces)
    if budget["faces"] > MAX_TOTAL_FACES:
        raise DtsError("too many faces in total")
    placed = raw.verts.astype(np.float64) @ place[:3, :3].T + place[:3, 3]
    if not np.isfinite(placed).all() or (len(placed) and float(np.abs(placed).max()) > MAX_COORD):
        raise DtsError("a placed vertex is non-finite or absurd")
    pos = placed.astype(np.float32)
    uvs = np.zeros((len(pos), 2), dtype=np.float32)
    m = min(len(pos), len(raw.tverts))
    uvs[:m] = raw.tverts[:m]
    builder.add("dts", pos, vertex_normals(pos, faces), uvs, faces, mats)


def parse_dts(data: bytes, time_limit: float = DEFAULT_TIME_LIMIT_S) -> Shape3D:
    """Parse a ``.dts`` file. Raises :class:`DtsError` for anything malformed, unsupported or over a limit."""
    if len(data) > MAX_FILE_BYTES:
        raise DtsError("file too large")
    data = bytes(data)
    deadline = time.monotonic() + time_limit
    size, at = len(data), 0

    def need(k: int) -> None:
        if size - at < k:
            raise DtsError("the file ends early")

    def u32() -> int:
        nonlocal at
        need(4)
        v = struct.unpack_from("<I", data, at)[0]
        at += 4
        return v

    def skip(k: int) -> None:
        nonlocal at
        need(k)
        at += k

    def check_time() -> None:
        if time.monotonic() > deadline:
            raise DtsError("parse time limit exceeded")

    def skip_bitset() -> None:
        u32()
        words = u32()
        if words > MAX_COUNT:
            raise DtsError("bad sequence bit set")
        skip(words * 4)

    version = u32() & 0xFF
    if version < MIN_VERSION or version > MAX_VERSION:
        raise DtsError("version %d is not read (versions %d to %d are)" % (version, MIN_VERSION, MAX_VERSION))
    words, start16, start8 = u32(), u32(), u32()
    if words > (size - at) // 4 or start16 > start8 or start8 > words:
        raise DtsError("the shape block does not fit the file")
    block = at
    at += words * 4

    num_seq = u32()
    if num_seq > MAX_COUNT:
        raise DtsError("bad sequence count")
    for _ in range(num_seq):
        if version > 21:
            skip(15 * 4)
            for _b in range(8):
                skip_bitset()
        else:
            skip(3 * 4 + 3 + 9 * 4)
            for _b in range(6):
                skip_bitset()
        check_time()
    need(1)
    at += 1                    # material list stream type
    num_mat = u32()
    if num_mat > MAX_MATERIALS:
        raise DtsError("too many materials")
    shape = Shape3D()
    for _ in range(num_mat):
        need(1)
        length = data[at]
        at += 1
        need(length)
        name = data[at:at + length].decode("latin-1").rstrip("\x00")
        at += length
        shape.materials.append(Material(name=name, color=DEFAULT_COLOR, texture=name))
    skip(num_mat * 4)          # each material's flags (translucency is not used)

    a = _Streams(data, block, words, start16, start8)
    cnt = a.count
    n_nodes = cnt(a.s32(), "node")
    n_objects = cnt(a.s32(), "object")
    n_decals = cnt(a.s32(), "decal")
    n_sub = cnt(a.s32(), "sub-shape")
    n_ifl = cnt(a.s32(), "IFL material")
    if n_nodes > MAX_NODES or n_objects > MAX_NODES:
        raise DtsError("too many nodes or objects")
    uscales = ascales = arbscales = ground = 0
    if version > 21:
        rots = cnt(a.s32(), "node rotation")
        trans = cnt(a.s32(), "node translation")
        uscales = cnt(a.s32(), "uniform scale")
        ascales = cnt(a.s32(), "aligned scale")
        arbscales = cnt(a.s32(), "arbitrary scale")
    else:
        states = a.s32() - n_nodes
        rots = trans = cnt(-1 if states < 0 else states, "node state")
    if version > 23:
        ground = cnt(a.s32(), "ground frame")
    n_obj_states = cnt(a.s32(), "object state")
    n_decal_states = cnt(a.s32(), "decal state")
    n_triggers = cnt(a.s32(), "trigger")
    n_details = cnt(a.s32(), "detail")
    n_meshes = cnt(a.s32(), "mesh")
    if n_meshes > MAX_MESHES:
        raise DtsError("too many meshes")
    n_skins = cnt(a.s32(), "skin") if version < 23 else 0
    n_names = cnt(a.s32(), "name")
    a.s32()
    a.s32()
    a.check_guard()
    a.skip32(1 + 1 + 3 + 6)
    a.check_guard()

    node_parent = []
    for _ in range(n_nodes):
        a.s32()
        node_parent.append(a.s32())
        a.skip32(3)
    a.check_guard()
    objects = []
    for _ in range(n_objects):
        a.s32()
        n_m, start_m, node = a.s32(), a.s32(), a.s32()
        a.skip32(2)
        objects.append((n_m, start_m, node))
    a.check_guard()
    a.skip32(n_decals * 5)
    a.check_guard()
    a.skip32(n_ifl * 5)
    a.check_guard()
    a.skip32(n_sub * 3)
    a.check_guard()
    a.skip32(n_sub * 3)
    a.check_guard()
    quats = [(a.s16(), a.s16(), a.s16(), a.s16()) for _ in range(n_nodes)]    # the 16-bit stream
    translations = [a.translation() for _ in range(n_nodes)]                          # the 32-bit stream
    node_local = [_quat_matrix(q, t) for q, t in zip(quats, translations)]
    a.skip32(trans * 3)
    a.skip16(rots * 4)
    a.check_guard()
    if version > 21:
        a.skip32(uscales + ascales * 3 + arbscales * 3)
        a.skip16(arbscales * 4)
        a.check_guard()
    if version > 23:
        a.skip32(ground * 3)
        a.skip16(ground * 4)
        a.check_guard()
    a.skip32(n_obj_states * 3)
    a.check_guard()
    a.skip32(n_decal_states)
    a.check_guard()
    a.skip32(n_triggers * 2)
    a.check_guard()
    details = []
    for i in range(n_details):
        if not i & 0x3FF:
            check_time()
        a.s32()
        sub_shape, object_detail, size_f = a.s32(), a.s32(), a.f32()
        a.skip32(3)
        details.append((sub_shape, object_detail, size_f))
    a.check_guard()

    pool: List[_Raw] = [_Raw() for _ in range(n_meshes)]
    budget = {"vertices": 0, "faces": 0}
    for i in range(n_meshes):
        mtype = a.s32()
        if mtype == MESH_NULL:
            continue
        if mtype == MESH_DECAL:
            raise DtsError("decal meshes are not read")
        if mtype not in (MESH_STANDARD, MESH_SKIN, MESH_SORTED):
            raise DtsError("unknown mesh type %d" % mtype)
        pool[i] = _read_mesh(a, version, mtype, pool, budget)
        check_time()
    a.check_guard()

    old_skins: List[_Raw] = []
    first_skin: List[int] = []
    num_skins: List[int] = []
    if version < 23:
        for i in range(n_names):
            if not i & 0xFF:
                check_time()
            n = 0
            while a.u8() != 0:
                n += 1
                if n > MAX_NAME_BYTES:
                    raise DtsError("a name is too long")
        a.check_guard()
        for i in range(n_details):
            if not i & 0x3FF:
                check_time()
            first_skin.append(a.s32())
        for i in range(n_details):
            if not i & 0x3FF:
                check_time()
            num_skins.append(a.s32())
        a.check_guard()
        if n_skins > MAX_MESHES:
            raise DtsError("too many skins")
        old_skins = [_Raw() for _ in range(n_skins)]
        for i in range(n_skins):
            old_skins[i] = _read_mesh(a, version, MESH_SKIN, old_skins, budget)
        a.check_guard()

    # The node chain's default pose, shape space.
    world: List[Optional[np.ndarray]] = [None] * n_nodes
    for root in range(n_nodes):
        chain, n, seen = [], root, set()
        while world[n] is None:
            if n in seen:
                raise DtsError("the node tree has a loop")
            seen.add(n)
            chain.append(n)
            p = node_parent[n]
            if p < 0:
                break
            if p >= n_nodes:
                raise DtsError("a node names a parent that is not there")
            n = p
        for k in reversed(chain):
            p = node_parent[k]
            world[k] = world[p] @ node_local[k] if p >= 0 else node_local[k]  # type: ignore[operator]
            if not np.abs(world[k][:3, 3]).max() <= MAX_COORD:  # type: ignore[index]
                raise DtsError("a node's placement is absurd")

    builder = PartBuilder(shape, DtsError)
    detail_num = next((d for d, (sub, _o, size_f) in enumerate(details) if size_f >= 0 and sub >= 0), -1)
    if detail_num >= 0:
        k = details[detail_num][1]
        for n_m, start_m, node in objects:
            if k < 0 or k >= n_m:
                continue
            mi = start_m + k
            if mi < 0 or mi >= len(pool) or not pool[mi].present:
                continue
            raw = pool[mi]
            place = np.identity(4)
            if raw.mtype != MESH_SKIN and 0 <= node < n_nodes:
                place = world[node]  # type: ignore[assignment]
            _add_mesh(shape, builder, raw, place, budget, deadline)
        if detail_num < len(first_skin):
            first, count = first_skin[detail_num], num_skins[detail_num]
            for i in range(max(first, 0), min(first + count, len(old_skins))):
                _add_mesh(shape, builder, old_skins[i], np.identity(4), budget, deadline)
    builder.finish()
    finish_bounds(shape)
    return shape


def load_dts(data: bytes, time_limit: float = DEFAULT_TIME_LIMIT_S) -> Optional[Shape3D]:
    """:func:`parse_dts` that never raises: None when the file cannot be used (the object stays a box)."""
    try:
        shape = parse_dts(data, time_limit)
    except (DtsError, ValueError, OverflowError, MemoryError, IndexError, struct.error):
        return None
    return None if shape.empty else shape
