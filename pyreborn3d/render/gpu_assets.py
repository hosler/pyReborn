"""GPU-side caches for shapes and textures, fed a little per frame by an :class:`AssetStore`.

Shapes are keyed by their lower-cased file name, textures by the bare lower-cased stem. Both caches
are bounded (entry count; textures also by bytes) and evict the least recently used entry. A name
whose file is missing or unusable is simply not available: callers draw the box or the material
colour instead.
"""
from __future__ import annotations

import time
from collections import OrderedDict
from typing import Any, Callable, List, Optional, Set, Tuple

import moderngl
import numpy as np

from ..content.assets import FRAME_BUDGET_S, KIND_IMAGE, KIND_SHAPE, SHAPE_EXTENSIONS, AssetStore, image_key, shape_key, shape_texture_names
from ..content.images import Image
from ..content.three_ds import MAX_PARTS, Shape3D

MAX_SHAPES = 64
MAX_TEXTURES = 128
MAX_TEXTURE_BYTES = 192 * 1024 * 1024
MAX_FAILED_MARKS = 2048


class ShapePart:
    def __init__(self, ctx: moderngl.Context, prog: moderngl.Program, positions: np.ndarray, normals: np.ndarray,
                 uvs: np.ndarray, indices: np.ndarray, color: Tuple[float, float, float], texture: str) -> None:
        data = np.concatenate([positions, normals, uvs], axis=1).astype(np.float32)
        self.vbo = ctx.buffer(data.tobytes())
        self.ibo = ctx.buffer(indices.astype(np.uint32).tobytes())
        self.vao = ctx.vertex_array(prog, [(self.vbo, "3f 3f 2f", "in_pos", "in_normal", "in_uv")], self.ibo,
                                    index_element_size=4)
        self.count = len(indices)
        self.color = color
        self.texture = texture

    def release(self) -> None:
        for r in (self.vao, self.ibo, self.vbo):
            r.release()


class ShapeGL:
    def __init__(self, parts: List[ShapePart], bounds: Tuple[Any, Any]) -> None:
        self.parts = parts
        self.bounds = bounds

    @property
    def triangles(self) -> int:
        return sum(p.count for p in self.parts) // 3

    def release(self) -> None:
        for p in self.parts:
            p.release()


class GpuAssets:
    def __init__(self, ctx: moderngl.Context, shape_program: moderngl.Program, store: Optional[AssetStore]) -> None:
        self.ctx = ctx
        self.prog = shape_program
        self.store = store
        self.shapes: "OrderedDict[str, ShapeGL]" = OrderedDict()
        self.textures: "OrderedDict[str, Tuple[moderngl.Texture, int]]" = OrderedDict()
        self.texture_bytes = 0
        self._failed_shapes: Set[str] = set()
        #: Shape keys the replicators use (:attr:`pyreborn3d.cover.Cover.shape_keys`, at most a handful). They do not
        #: count against MAX_SHAPES, so a replicator's shape never evicts a scene object's, and the object shapes
        #: never evict theirs: both would refetch each other forever.
        self.replica_keys: Set[str] = set()
        self._failed_textures: Set[str] = set()
        #: Called with the (bounded, sanitised) texture names of each shape that finishes loading; the
        #: app points it at the session so the names are requested from the server.
        self.texture_sink: Optional[Callable[[List[str]], None]] = None
        #: Texture keys the server refused (the session's set): they are not looked for again.
        self.refused_textures: Set[str] = set()

    # -- lookups (never block; request the file when it is not here yet) ------

    def shape(self, name: str) -> Optional[ShapeGL]:
        key = shape_key(name)
        if not key or not key.endswith(SHAPE_EXTENSIONS) or self.store is None:
            return None
        hit = self.shapes.get(key)
        if hit is not None:
            self.shapes.move_to_end(key)
            return hit
        if key not in self._failed_shapes:
            self.store.want(KIND_SHAPE, key)
        return None

    def texture(self, name: str) -> Optional[moderngl.Texture]:
        key = image_key(name)
        if not key or self.store is None:
            return None
        hit = self.textures.get(key)
        if hit is not None:
            self.textures.move_to_end(key)
            return hit[0]
        if key not in self._failed_textures and key not in self.refused_textures:
            self.store.want(KIND_IMAGE, key)
        return None

    # -- per frame ------------------------------------------------------------

    def update(self, budget_s: float = FRAME_BUDGET_S) -> int:
        """Upload finished files until ``budget_s`` is spent (one always goes); returns how many were taken.

        Reading and decoding happen on the store's worker thread; this is the only place GL objects
        are made for them, and it runs on the frame thread.
        """
        if self.store is None:
            return 0
        began = time.perf_counter()
        count = 0
        while True:
            got = self.store.take()
            if got is None:
                return count
            kind, key, result = got
            if kind == KIND_SHAPE:
                self._add_shape(key, result)    # type: ignore[arg-type]
            else:
                self._add_texture(key, result)  # type: ignore[arg-type]
            count += 1
            if time.perf_counter() - began >= budget_s:
                return count

    def _mark_failed(self, marks: Set[str], key: str) -> None:
        if len(marks) >= MAX_FAILED_MARKS:
            marks.clear()
        marks.add(key)

    def _add_shape(self, key: str, shape: Optional[Shape3D]) -> None:
        if shape is None or not 0 < len(shape.parts) <= MAX_PARTS:
            self._mark_failed(self._failed_shapes, key)
            return
        parts = [ShapePart(self.ctx, self.prog, p.positions, p.normals, p.uvs, p.indices,
                           shape.materials[p.material].color, shape.materials[p.material].texture)
                 for p in shape.parts]
        self.shapes[key] = ShapeGL(parts, (shape.bounds_min, shape.bounds_max))
        if self.texture_sink is not None:
            names = shape_texture_names(shape)
            if names:
                self.texture_sink(names)    # a texture that lands later is found by the next frame's lookup
        self._evict_shapes()

    def _evict_shapes(self) -> None:
        """Drop the least recently used shapes until at most MAX_SHAPES are held, the replicators' not counted."""
        held = [k for k in self.shapes if k not in self.replica_keys]
        for k in held[:max(0, len(held) - MAX_SHAPES)]:
            self.shapes.pop(k).release()

    def _add_texture(self, key: str, image: Optional[Image]) -> None:
        if image is None:
            self._mark_failed(self._failed_textures, key)
            return
        tex = self.ctx.texture((image.width, image.height), 4, image.rgba)
        tex.build_mipmaps()
        tex.filter = (moderngl.LINEAR_MIPMAP_LINEAR, moderngl.LINEAR)
        tex.anisotropy = 4.0
        size = image.width * image.height * 4 * 4 // 3
        self.textures[key] = (tex, size)
        self.texture_bytes += size
        while len(self.textures) > MAX_TEXTURES or (self.texture_bytes > MAX_TEXTURE_BYTES and len(self.textures) > 1):
            _k, (old, old_size) = self.textures.popitem(last=False)
            old.release()
            self.texture_bytes -= old_size

    def release(self) -> None:
        for shape in self.shapes.values():
            shape.release()
        self.shapes.clear()
        for tex, _size in self.textures.values():
            tex.release()
        self.textures.clear()
        self.texture_bytes = 0
        if self.store is not None:
            self.store.close()


def unresolved_assets(world: Any, gpu: "GpuAssets") -> int:
    """How many shapes and textures the scene names that are neither loaded nor given up on: the shape files
    of the world's objects, the pictures of the loaded shapes' parts and of the terrain's materials. Zero means
    everything the next frame would draw has been resolved (a failed or refused file counts as resolved: it
    draws as the box or the flat colour). Zero too without a store."""
    if gpu.store is None:
        return 0
    pending: Set[str] = set()
    shape_seen: Set[str] = set()
    for obj in getattr(world, "objects", {}).values():
        if getattr(obj, "class_name", "") != "GameObject" or not obj.shape:
            continue
        key = shape_key(obj.shape)
        if not key or not key.endswith(SHAPE_EXTENSIONS) or key in shape_seen:
            continue
        shape_seen.add(key)
        shape = gpu.shapes.get(key)
        if shape is None:
            if key not in gpu._failed_shapes:
                pending.add("shape:" + key)
            continue
        for part in shape.parts:
            if part.texture:
                _note_texture(gpu, part.texture, pending)
    for name in getattr(world, "materials", ()) or ():
        _note_texture(gpu, name, pending)
    cover = getattr(world, "cover", None)
    for name in cover.slot_names if cover is not None else ():
        _note_texture(gpu, name, pending)
    return len(pending)


def _note_texture(gpu: "GpuAssets", name: str, pending: Set[str]) -> None:
    key = image_key(name)
    if key and key not in gpu.textures and key not in gpu._failed_textures and key not in gpu.refused_textures:
        pending.add("image:" + key)
