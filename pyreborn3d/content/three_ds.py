"""The 3D Studio ``.3ds`` reader.

Ported from third-party/graal-client-repro/common/cpp/graal3dengine/render/read_3ds.cpp
(Apache-2.0, see NOTICE and LICENSES/Apache-2.0.txt). The file is read as a specification only:
this is a Python rewrite with hostile-input limits added.

Rules kept from the original:

* chunks are a 16-bit id plus a 32-bit length that counts the six header bytes; little-endian;
* vertices are stored in world space already (the mesh matrix only places the pivot), so they
  are used as stored; the matrix is parsed and exposed but never applied;
* a ``Col-`` mesh is a collision hull that the real client draws like any other, so it is kept;
* faces whose group names no material are not drawn;
* the texture v coordinate counts from the bottom of the image, so it is flipped;
* normals are computed here (area-weighted, smoothed over every face a vertex belongs to).

Output is plain arrays, one :class:`Part` per material, merged across meshes. A file that breaks any limit
or any bound makes :func:`load_3ds` return None and :func:`parse_3ds` raise :class:`ThreeDSError`.
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Dict, Iterator, List, Optional, Tuple

import numpy as np

MAX_FILE_BYTES = 8 * 1024 * 1024
MAX_DEPTH = 8                    # chunk nesting; a real file nests 6 deep
MAX_CHUNKS = 400_000
MAX_MESHES = 4096
MAX_MATERIALS = 256
MAX_MESH_VERTICES = 65535        # the format's own 16-bit count
MAX_MESH_FACES = 65535
MAX_TOTAL_VERTICES = 1_000_000
MAX_TOTAL_FACES = 1_000_000
MAX_NAME_BYTES = 255
MAX_COORD = 1.0e7
MAX_PARTS = 256                  # parts (one per material) in one shape
MAX_SHAPE_TRIANGLES = 250_000    # drawn triangles in one shape
DEFAULT_TIME_LIMIT_S = 0.15      # real files parse in 1 to 30 ms
DEFAULT_COLOR = (0.8, 0.8, 0.8)

MAIN = 0x4D4D
EDITOR = 0x3D3D
OBJECT = 0x4000
TRIMESH = 0x4100
VERTICES = 0x4110
FACES = 0x4120
FACE_MATERIAL = 0x4130
TEXCOORDS = 0x4140
MESH_MATRIX = 0x4160
MATERIAL = 0xAFFF
MATERIAL_NAME = 0xA000
DIFFUSE = 0xA020
TEXTURE_MAP = 0xA200
MAP_FILE = 0xA300
COLOR_F, COLOR_B, COLOR_B_GAMMA, COLOR_F_GAMMA = 0x0010, 0x0011, 0x0012, 0x0013


class ThreeDSError(ValueError):
    """The file is malformed or breaks a limit."""


@dataclass
class Material:
    name: str = ""
    color: Tuple[float, float, float] = DEFAULT_COLOR
    texture: str = ""        # the map file name as stored (extension and case untouched)


@dataclass
class Part:
    """The triangles of one mesh that share one material."""

    mesh: str
    material: int                 # index into Shape3D.materials
    positions: np.ndarray         # float32 (n, 3)
    normals: np.ndarray           # float32 (n, 3)
    uvs: np.ndarray               # float32 (n, 2), v already flipped for a top-row-first image
    indices: np.ndarray           # uint32 (3 * triangles,), into the arrays above


@dataclass
class Shape3D:
    materials: List[Material] = field(default_factory=list)
    parts: List[Part] = field(default_factory=list)
    mesh_matrices: Dict[str, np.ndarray] = field(default_factory=dict)   # name -> float32 (4, 3), informational
    bounds_min: Tuple[float, float, float] = (0.0, 0.0, 0.0)
    bounds_max: Tuple[float, float, float] = (0.0, 0.0, 0.0)
    dropped_faces: int = 0        # faces that named no material, or an unknown one

    @property
    def triangle_count(self) -> int:
        return sum(len(p.indices) // 3 for p in self.parts)

    @property
    def vertex_count(self) -> int:
        return sum(len(p.positions) for p in self.parts)

    @property
    def empty(self) -> bool:
        return not self.parts


class _Walk:
    """Shared limits state for one parse."""

    def __init__(self, data: bytes, time_limit: float) -> None:
        self.data = data
        self.deadline = time.monotonic() + time_limit
        self.chunks = 0
        self.vertices = 0
        self.faces = 0

    def check_time(self) -> None:
        if time.monotonic() > self.deadline:
            raise ThreeDSError("parse time limit exceeded")

    def children(self, begin: int, end: int, depth: int) -> Iterator[Tuple[int, int, int]]:
        """Yield (id, payload_begin, payload_end) for each chunk in [begin, end)."""
        if depth > MAX_DEPTH:
            raise ThreeDSError("chunks nest too deeply")
        data, at = self.data, begin
        while end - at >= 6:
            self.chunks += 1
            if self.chunks > MAX_CHUNKS:
                raise ThreeDSError("too many chunks")
            if not self.chunks & 0xFF:
                self.check_time()
            cid = data[at] | (data[at + 1] << 8)
            length = int.from_bytes(data[at + 2:at + 6], "little")
            if length < 6 or length > end - at:
                raise ThreeDSError("a chunk runs past its parent")
            yield cid, at + 6, at + length
            at += length

    def cstr(self, at: int, end: int) -> Tuple[str, int]:
        """A NUL-terminated name starting at ``at``; returns (text, offset after the NUL)."""
        stop = self.data.find(b"\x00", at, min(end, at + MAX_NAME_BYTES + 1))
        if stop < 0:
            raise ThreeDSError("unterminated or oversized name")
        return self.data[at:stop].decode("latin-1"), stop + 1

    def u16(self, at: int, end: int) -> int:
        if end - at < 2:
            raise ThreeDSError("count runs past its chunk")
        return self.data[at] | (self.data[at + 1] << 8)

    def array(self, at: int, end: int, dtype: str, count: int) -> np.ndarray:
        size = count * np.dtype(dtype).itemsize
        if at < 0 or size > end - at:
            raise ThreeDSError("array runs past its chunk")
        return np.frombuffer(self.data, dtype=dtype, count=count, offset=at)


def _read_color(w: _Walk, begin: int, end: int, depth: int) -> Tuple[float, float, float]:
    """The plain colour wins over a gamma-corrected one; the gamma one is used when alone."""
    plain: Optional[Tuple[float, float, float]] = None
    gamma: Optional[Tuple[float, float, float]] = None
    for cid, b, e in w.children(begin, end, depth):
        if cid in (COLOR_F, COLOR_F_GAMMA):
            vals = w.array(b, e, "<f4", 3)
            if not np.isfinite(vals).all():
                raise ThreeDSError("non-finite colour")
            rgb = tuple(float(min(max(v, 0.0), 1.0)) for v in vals)
        elif cid in (COLOR_B, COLOR_B_GAMMA):
            if e - b < 3:
                raise ThreeDSError("colour runs past its chunk")
            rgb = tuple(w.data[b + i] / 255.0 for i in range(3))
        else:
            continue
        if cid in (COLOR_F, COLOR_B):
            plain = rgb  # type: ignore[assignment]
        else:
            gamma = rgb  # type: ignore[assignment]
    return plain or gamma or DEFAULT_COLOR


def _read_material(w: _Walk, begin: int, end: int, depth: int) -> Material:
    m = Material()
    for cid, b, e in w.children(begin, end, depth):
        if cid == MATERIAL_NAME:
            m.name = w.cstr(b, e)[0]
        elif cid == DIFFUSE:
            m.color = _read_color(w, b, e, depth + 1)
        elif cid == TEXTURE_MAP:
            for sid, sb, se in w.children(b, e, depth + 1):
                if sid == MAP_FILE:
                    m.texture = w.cstr(sb, se)[0]
    return m


def vertex_normals(pos: np.ndarray, faces: np.ndarray) -> np.ndarray:
    a, b, c = pos[faces[:, 0]], pos[faces[:, 1]], pos[faces[:, 2]]
    face_n = np.cross((b - a).astype(np.float64), (c - a).astype(np.float64))   # length = twice the area
    acc = np.zeros((len(pos), 3), dtype=np.float64)
    for k in range(3):
        np.add.at(acc, faces[:, k], face_n)
    length = np.linalg.norm(acc, axis=1, keepdims=True)
    return np.where(length > 1e-20, acc / np.maximum(length, 1e-20), np.array([0.0, 0.0, 1.0])).astype(np.float32)


class _Mesh:
    def __init__(self, name: str) -> None:
        self.name = name
        self.positions: Optional[np.ndarray] = None
        self.uvs: Optional[np.ndarray] = None
        self.faces: Optional[np.ndarray] = None
        self.groups: List[Tuple[str, np.ndarray]] = []
        self.matrix: Optional[np.ndarray] = None


def _read_mesh(w: _Walk, name: str, begin: int, end: int, depth: int) -> _Mesh:
    mesh = _Mesh(name)
    for cid, b, e in w.children(begin, end, depth):
        if cid == VERTICES:
            n = w.u16(b, e)
            if n > MAX_MESH_VERTICES:
                raise ThreeDSError("too many vertices in a mesh")
            w.vertices += n
            if w.vertices > MAX_TOTAL_VERTICES:
                raise ThreeDSError("too many vertices in total")
            pos = w.array(b + 2, e, "<f4", 3 * n).reshape(n, 3)
            if not np.isfinite(pos).all() or (n and float(np.abs(pos).max()) > MAX_COORD):
                raise ThreeDSError("non-finite or absurd vertex coordinate")
            mesh.positions = pos.astype(np.float32)
        elif cid == TEXCOORDS:
            n = w.u16(b, e)
            uv = w.array(b + 2, e, "<f4", 2 * n).reshape(n, 2)
            mesh.uvs = np.where(np.isfinite(uv), uv, 0.0).astype(np.float32)
        elif cid == MESH_MATRIX:
            mesh.matrix = w.array(b, e, "<f4", 12).reshape(4, 3).copy()
        elif cid == FACES:
            n = w.u16(b, e)
            if n > MAX_MESH_FACES:
                raise ThreeDSError("too many faces in a mesh")
            w.faces += n
            if w.faces > MAX_TOTAL_FACES:
                raise ThreeDSError("too many faces in total")
            raw = w.array(b + 2, e, "<u2", 4 * n).reshape(n, 4)
            mesh.faces = raw[:, :3].astype(np.uint32)
            for sid, sb, se in w.children(b + 2 + 8 * n, e, depth + 1):
                if sid == FACE_MATERIAL:
                    mat, after = w.cstr(sb, se)
                    k = w.u16(after, se)
                    mesh.groups.append((mat, w.array(after + 2, se, "<u2", k).astype(np.uint32)))
    return mesh


class PartBuilder:
    """Collects the triangles of every mesh per material and emits one :class:`Part` per material.

    Merging across meshes keeps a hostile file from fanning out into thousands of tiny parts (each
    one costs three GL objects and a draw call). Each part gets only the vertices its faces use.
    Raises ``error`` when the shape would pass :data:`MAX_PARTS` or :data:`MAX_SHAPE_TRIANGLES`.
    """

    def __init__(self, shape: Shape3D, error: type = ThreeDSError) -> None:
        self.shape = shape
        self.error = error
        self.triangles = 0
        self._by_material: Dict[int, List[Tuple[str, np.ndarray, np.ndarray, np.ndarray, np.ndarray]]] = {}

    def add(self, name: str, positions: np.ndarray, normals: np.ndarray, uvs: np.ndarray, faces: np.ndarray,
            assigned: np.ndarray) -> None:
        """Take the faces of one mesh; faces with ``assigned < 0`` are dropped (and counted).

        One sort and one ``np.unique`` per mesh, not per material: a mesh that names hundreds of
        one-face material groups costs a few array operations plus a slice per group.
        """
        keep = assigned >= 0
        self.shape.dropped_faces += int((~keep).sum())
        if not keep.any():
            return
        tri, mat = faces[keep], assigned[keep]
        self.triangles += len(tri)
        if self.triangles > MAX_SHAPE_TRIANGLES:
            raise self.error("too many triangles in a shape")
        order = np.argsort(mat, kind="stable")
        tri, mat = tri[order], mat[order]
        mats, tri_start = np.unique(mat, return_index=True)
        if len(set(mats.tolist()) | set(self._by_material)) > MAX_PARTS:
            raise self.error("too many parts in a shape")
        n = len(positions)
        key = mat[:, None] * n + tri.astype(np.int64)
        used, inverse = np.unique(key.reshape(-1), return_inverse=True)
        used_mat = used // n
        used_vert = used - used_mat * n
        inverse = inverse.reshape(-1, 3)
        vert_start = np.searchsorted(used_mat, mats)
        tri_end = np.append(tri_start[1:], len(mat)).tolist()
        vert_end = np.append(vert_start[1:], len(used)).tolist()
        for k, m in enumerate(mats.tolist()):
            t0, t1, v0, v1 = int(tri_start[k]), tri_end[k], int(vert_start[k]), vert_end[k]
            verts = used_vert[v0:v1]
            self._by_material.setdefault(int(m), []).append(
                (name, positions[verts], normals[verts], uvs[verts], (inverse[t0:t1] - v0).astype(np.uint32)))

    def finish(self) -> None:
        for mat in sorted(self._by_material):
            chunks = self._by_material[mat]
            offsets = np.cumsum([0] + [len(c[1]) for c in chunks[:-1]], dtype=np.uint32)
            self.shape.parts.append(Part(
                chunks[0][0], mat,
                np.concatenate([c[1] for c in chunks]), np.concatenate([c[2] for c in chunks]),
                np.concatenate([c[3] for c in chunks]),
                np.concatenate([c[4] + off for c, off in zip(chunks, offsets)]).reshape(-1).astype(np.uint32)))
        self._by_material.clear()


def finish_bounds(shape: Shape3D) -> None:
    if shape.parts:
        lo = np.min([p.positions.min(axis=0) for p in shape.parts], axis=0)
        hi = np.max([p.positions.max(axis=0) for p in shape.parts], axis=0)
        shape.bounds_min = tuple(float(v) for v in lo)    # type: ignore[assignment]
        shape.bounds_max = tuple(float(v) for v in hi)    # type: ignore[assignment]


def _parts_for(mesh: _Mesh, index_of: Dict[str, int], shape: Shape3D, builder: PartBuilder) -> None:
    if mesh.positions is None or mesh.faces is None or len(mesh.faces) == 0:
        return
    n = len(mesh.positions)
    if int(mesh.faces.max()) >= n:
        raise ThreeDSError("a face names a vertex the mesh does not have")
    normals = vertex_normals(mesh.positions, mesh.faces)
    uvs = np.zeros((n, 2), dtype=np.float32)
    if mesh.uvs is not None:
        m = min(n, len(mesh.uvs))
        uvs[:m, 0] = mesh.uvs[:m, 0]
        uvs[:m, 1] = 1.0 - mesh.uvs[:m, 1]
    assigned = np.full(len(mesh.faces), -1, dtype=np.int64)
    for mat_name, face_ids in mesh.groups:
        ids = face_ids[face_ids < len(mesh.faces)]
        assigned[ids] = index_of.get(mat_name, -1)
    builder.add(mesh.name, mesh.positions, normals, uvs, mesh.faces, assigned)
    if mesh.matrix is not None:
        shape.mesh_matrices[mesh.name] = mesh.matrix


def parse_3ds(data: bytes, time_limit: float = DEFAULT_TIME_LIMIT_S) -> Shape3D:
    """Parse a ``.3ds`` file. Raises :class:`ThreeDSError` for anything malformed or over a limit."""
    if len(data) > MAX_FILE_BYTES:
        raise ThreeDSError("file too large")
    if len(data) < 6:
        raise ThreeDSError("file too short")
    w = _Walk(bytes(data), time_limit)
    shape = Shape3D()
    index_of: Dict[str, int] = {}
    meshes: List[_Mesh] = []
    main_len = int.from_bytes(w.data[2:6], "little")
    if (w.data[0] | (w.data[1] << 8)) != MAIN or main_len < 6 or main_len > len(w.data):
        raise ThreeDSError("not a 3D Studio file")
    for cid, b, e in w.children(6, main_len, 1):
        if cid != EDITOR:
            continue
        for eid, eb, ee in w.children(b, e, 2):
            if eid == MATERIAL:
                if len(shape.materials) >= MAX_MATERIALS:
                    raise ThreeDSError("too many materials")
                mat = _read_material(w, eb, ee, 3)
                index_of[mat.name] = len(shape.materials)
                shape.materials.append(mat)
            elif eid == OBJECT:
                name, after = w.cstr(eb, ee)
                for oid, ob, oe in w.children(after, ee, 3):
                    if oid == TRIMESH:
                        if len(meshes) >= MAX_MESHES:
                            raise ThreeDSError("too many meshes")
                        meshes.append(_read_mesh(w, name, ob, oe, 4))
    builder = PartBuilder(shape)
    for mesh in meshes:
        _parts_for(mesh, index_of, shape, builder)
        w.check_time()
    builder.finish()
    finish_bounds(shape)
    return shape


def load_3ds(data: bytes, time_limit: float = DEFAULT_TIME_LIMIT_S) -> Optional[Shape3D]:
    """:func:`parse_3ds` that never raises: None for any file that cannot be used (the object
    stays a box). Callers count the failures."""
    try:
        shape = parse_3ds(data, time_limit)
    except (ThreeDSError, ValueError, OverflowError, MemoryError, IndexError):
        return None
    return None if shape.empty else shape


__all__ = ["Material", "Part", "Shape3D", "ThreeDSError", "parse_3ds", "load_3ds"]
