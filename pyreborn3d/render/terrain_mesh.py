"""Terrain chunk meshes, pure numpy (no GL), so they can be tested without a display.

A chunk is 16 x 16 squares, drawn from a 17 x 17 grid of vertices. Vertex (x, y) of chunk
(cx, cy) sits at square corner (cx*16 + x, cy*16 + y); the last row and column are the next
chunk's first samples, read from it when it has arrived and replicated from this chunk's edge
when it has not. Normals use central differences over the same padded window, so they stay
smooth across chunk borders. Squares flagged as holes get no triangles.

Vertex layout, float32 x 9: position (3), normal (3), colour (3). Indices are uint16, two
counter-clockwise triangles (seen from above, +z) per square.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import numpy as np

CHUNK = 16
VERTS = CHUNK + 1
HEIGHT_UNITS_PER_METRE = 8.0

#: (height in world units, rgb) stops for the height ramp.
HEIGHT_RAMP = (
    (0.0, (0.80, 0.74, 0.52)),
    (12.0, (0.74, 0.70, 0.46)),
    (18.0, (0.38, 0.58, 0.26)),
    (34.0, (0.30, 0.50, 0.22)),
    (44.0, (0.52, 0.46, 0.38)),
    (60.0, (0.94, 0.94, 0.96)),
)
ROCK_COLOR = (0.47, 0.43, 0.38)
#: Slope (1 - normal.z) at which rock starts to show, and at which it is fully rock.
ROCK_SLOPE_START = 0.12
ROCK_SLOPE_FULL = 0.45


@dataclass
class ChunkMesh:
    vertices: np.ndarray    # float32 (n, 9)
    indices: np.ndarray     # uint16 (m,)

    @property
    def triangle_count(self) -> int:
        return len(self.indices) // 3


def _chunk_array(chunk: Any, attr: str) -> np.ndarray:
    return np.asarray(getattr(chunk, attr), dtype=np.float64).reshape(CHUNK, CHUNK)


def height_window(chunks: dict, cx: int, cy: int) -> np.ndarray:
    """Heights (world units) of the 19 x 19 samples around chunk (cx, cy): one ring on each side
    of its 17 x 17 vertices. Missing neighbours are replicated from this chunk's own edge."""
    big = np.full((3 * CHUNK, 3 * CHUNK), np.nan)
    for dy in (-1, 0, 1):
        for dx in (-1, 0, 1):
            chunk = chunks.get((cx + dx, cy + dy))
            if chunk is not None:
                big[(dy + 1) * CHUNK:(dy + 2) * CHUNK, (dx + 1) * CHUNK:(dx + 2) * CHUNK] = (
                    _chunk_array(chunk, "heights") / HEIGHT_UNITS_PER_METRE)
    window = big[CHUNK - 1:CHUNK + VERTS + 1, CHUNK - 1:CHUNK + VERTS + 1].copy()
    own = big[CHUNK:2 * CHUNK, CHUNK:2 * CHUNK]
    idx = np.clip(np.arange(VERTS + 2) - 1, 0, CHUNK - 1)
    return np.where(np.isnan(window), own[np.ix_(idx, idx)], window)


def height_colors(z: np.ndarray, slope: np.ndarray) -> np.ndarray:
    """Per-vertex colour from height (ramp) and slope (toward bare rock). Shape (..., 3)."""
    stops = np.array([s[0] for s in HEIGHT_RAMP])
    rgb = np.stack([np.interp(z, stops, [s[1][c] for s in HEIGHT_RAMP]) for c in range(3)], axis=-1)
    t = np.clip((slope - ROCK_SLOPE_START) / (ROCK_SLOPE_FULL - ROCK_SLOPE_START), 0.0, 1.0)[..., None]
    return rgb * (1.0 - t) + np.asarray(ROCK_COLOR) * t


def build_chunk_mesh(terrain: Any, cx: int, cy: int) -> ChunkMesh:
    """Mesh for chunk (cx, cy) of ``terrain`` (needs ``chunks``, ``square_size``, ``origin``).

    Raises KeyError when the chunk is absent and ValueError for a square size of zero.
    """
    if terrain.square_size <= 0:
        raise ValueError("terrain square size is not known yet")
    chunk = terrain.chunks[(cx, cy)]
    sq = float(terrain.square_size)
    win = height_window(terrain.chunks, cx, cy)
    z = win[1:VERTS + 1, 1:VERTS + 1]
    dzdx = (win[1:VERTS + 1, 2:VERTS + 2] - win[1:VERTS + 1, 0:VERTS]) / (2.0 * sq)
    dzdy = (win[2:VERTS + 2, 1:VERTS + 1] - win[0:VERTS, 1:VERTS + 1]) / (2.0 * sq)
    normals = np.stack([-dzdx, -dzdy, np.ones_like(dzdx)], axis=-1)
    normals /= np.linalg.norm(normals, axis=-1, keepdims=True)

    ox, oy = terrain.origin
    xs = ox + (cx * CHUNK + np.arange(VERTS)) * sq
    ys = oy + (cy * CHUNK + np.arange(VERTS)) * sq
    gx, gy = np.meshgrid(xs, ys)
    pos = np.stack([gx, gy, z], axis=-1)
    colors = height_colors(z, 1.0 - normals[..., 2])
    vertices = np.concatenate([pos, normals, colors], axis=-1).reshape(-1, 9).astype(np.float32)

    holes = np.asarray(chunk.holes, dtype=bool).reshape(CHUNK, CHUNK)
    sy, sx = np.nonzero(~holes)
    a = sy * VERTS + sx
    b = a + 1
    c = a + VERTS + 1
    d = a + VERTS
    indices = np.stack([a, b, c, a, c, d], axis=-1).reshape(-1).astype(np.uint16)
    return ChunkMesh(vertices, indices)


def with_neighbours(coords, existing) -> list:
    """The chunks to rebuild when ``coords`` changed: each one, plus the neighbours below and to
    the left of it that exist (their last vertex row and column read the changed chunk)."""
    out = set()
    for (x, y) in coords:
        for dx, dy in ((0, 0), (-1, 0), (0, -1), (-1, -1)):
            key = (x + dx, y + dy)
            if key in existing:
                out.add(key)
    return sorted(out)
