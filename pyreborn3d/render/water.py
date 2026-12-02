"""Water surfaces from WaterBlock ghosts: validation and mesh, pure numpy (no GL).

What the notes state (third-party/Graal_analysis/torque/terrain-512.md section 5, lab runs on 5.12):

* The block runs from its position (a corner, not the centre) to position + scale, turns about its position,
  and its surface is at position z + scale z. Scale x and y are the footprint in metres.
* Waves: ``height = surface + 0.25 * m * (sin(w*t + k*x) + sin(w*t + k*y))`` with m the wave magnitude, x and
  y in world units, k = 0.050 per unit and w = 0.983 rad/s. The waves follow world position, not the corner.
  The vertex shader in the renderer evaluates exactly this; the phase offset is not in the notes (taken as 0).
* The surface texture is the first of the five texture names; it goes through the normal asset path.

What the notes do not state, so it is this client's own choice (flagged here, not documented behaviour): the
texture repeat (one picture per ``TEXTURE_METRES``), the opacity when the field is 0, the flat tint when the
picture is missing, no lighting, no shore band, no environment map, no under-water overlay.

The ghost comes from an untrusted server: :func:`sanitize_surface` re-validates every field and returns None
for a block that cannot be drawn; counts and sizes are capped.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

import numpy as np

from ..sanitize import image_key

#: The wave constants of the lab fit.
WAVE_K = 0.050
WAVE_W = 0.983
WAVE_AMPLITUDE = 0.25
WAVE_PERIOD = 2.0 * math.pi / WAVE_W

MAX_BLOCKS = 64
MAX_COORD = 1.0e6          # |position|, |surface height|
MAX_EXTENT = 16384.0       # metres per side
MAX_WAVE = 16.0            # wave magnitude
CELL_METRES = 16.0         # vertex spacing (a wavelength is about 126 m: eight segments per wave)
MAX_CELLS = 64             # per side; a larger block gets coarser cells
TEXTURE_METRES = 16.0      # own choice: one picture repeat per this many metres
DEFAULT_ALPHA = 0.6        # own choice, when the opacity field is 0 or unusable
MIN_ALPHA = 0.1
TINT = (0.18, 0.38, 0.55)  # own choice: the flat colour while the picture is missing
#: The surface is pulled toward the camera so it wins a tie with the terrain at the shoreline: WORLD_BIAS_M metres
#: along the ray to the eye, at any distance, plus STEP_BIAS in normalised depth (four steps of a 24-bit buffer) for the far field where
#: one step is wider than that. A fixed depth fraction would grow with distance squared over the near plane
#: (1e-5 was 1.1 m at 300 m with a 0.4 m near plane) and drown land that stands 25 cm above the water. 5 cm: a surface 1 cm under the ground
#: still wins when it is seen 28 degrees below the horizon (the depth gap along the ray is the height gap over the sine of that angle).
WORLD_BIAS_M = 0.05
STEP_BIAS = 4.0 * 2.0 ** -23


def bias_terms(near: float, far: float) -> Tuple[float, float]:
    """(metres, step) for the vertex shader: each vertex moves ``metres`` along its ray to the eye (it keeps its
    screen position, and the move interpolates linearly), then ``gl_Position.z -= step * w``. The clip planes do
    not enter: the earlier form added ``k / w`` to clip z per vertex, which is a huge pull at a vertex a few metres
    from the eye (the sea mesh has 16 m cells), and the triangle inherited it over the ground nearby."""
    return WORLD_BIAS_M, STEP_BIAS


@dataclass(frozen=True)
class WaterSurface:
    index: int
    origin: Tuple[float, float]
    axis_u: Tuple[float, float]       # unit vector of the block's own +x in world xy
    axis_v: Tuple[float, float]       # of its own +y
    extent: Tuple[float, float]
    height: float                     # surface z at rest
    wave: float                       # wave magnitude
    alpha: float
    texture: str                      # image key of the surface texture, '' for none
    ignore_terrain: bool

    @property
    def centre(self) -> Tuple[float, float]:
        sx, sy = self.extent
        return (self.origin[0] + 0.5 * (self.axis_u[0] * sx + self.axis_v[0] * sy),
                self.origin[1] + 0.5 * (self.axis_u[1] * sx + self.axis_v[1] * sy))

    def key(self) -> Tuple[Any, ...]:
        return (self.origin, self.axis_u, self.axis_v, self.extent, self.height)


def _finite_tuple(values: Any, n: int, limit: float) -> Optional[Tuple[float, ...]]:
    try:
        out = tuple(float(v) for v in values)
    except (TypeError, ValueError, OverflowError):
        return None
    if len(out) != n or not all(math.isfinite(v) and abs(v) <= limit for v in out):
        return None
    return out


def sanitize_surface(index: int, st: Any) -> Optional[WaterSurface]:
    """The drawable surface for a WaterBlock state, or None when a field is unusable."""
    pos = _finite_tuple(getattr(st, "position", None), 3, MAX_COORD)
    scale = _finite_tuple(getattr(st, "scale", None), 3, MAX_COORD)
    quat = _finite_tuple(getattr(st, "rotation", None), 4, 4.0)
    if pos is None or scale is None or quat is None:
        return None
    sx, sy, sz = scale
    if not (0.0 < sx <= MAX_EXTENT and 0.0 < sy <= MAX_EXTENT):
        return None
    height = pos[2] + sz
    if abs(height) > MAX_COORD:
        return None
    # Only the turn about z is meaningful for a flat surface. A positive angle turns clockwise from above (the
    # engine's convention, space.py), which matches the lab footprint of a block turned 90 degrees about z
    # (x 0..256, y -512..0) when that turn is the positive one; the sign of the lab's quaternion is unconfirmed.
    yaw = 2.0 * math.atan2(quat[2], quat[3])
    c, s = math.cos(yaw), math.sin(yaw)
    try:
        wave = float(getattr(st, "wave_magnitude", 0.0))
        opacity = float(getattr(st, "opacity", 0.0))
    except (TypeError, ValueError, OverflowError):
        return None
    wave = min(max(wave, 0.0), MAX_WAVE) if math.isfinite(wave) else 0.0
    alpha = min(max(opacity, MIN_ALPHA), 1.0) if math.isfinite(opacity) and opacity > 0.0 else DEFAULT_ALPHA
    textures = getattr(st, "textures", ())
    name = textures[0] if isinstance(textures, (tuple, list)) and textures and isinstance(textures[0], str) else ""
    return WaterSurface(index=int(index), origin=(pos[0], pos[1]), axis_u=(c, -s), axis_v=(s, c),
                        extent=(sx, sy), height=height, wave=wave, alpha=alpha,
                        texture=image_key(name) if name else "", ignore_terrain=bool(getattr(st, "ignore_terrain", False)))


def surfaces(water: Dict[int, Any]) -> List[WaterSurface]:
    """The drawable surfaces of ``world.water``: at most MAX_BLOCKS, in index order."""
    out = []
    for index in sorted(water)[:MAX_BLOCKS * 4]:
        surf = sanitize_surface(index, water[index])
        if surf is not None:
            out.append(surf)
            if len(out) >= MAX_BLOCKS:
                break
    return out


def surface_mesh(surf: WaterSurface) -> Tuple[np.ndarray, np.ndarray]:
    """(vertices float32 (n, 3) world positions at rest, indices uint16): a grid of up to MAX_CELLS squared
    cells, two triangles each, counter-clockwise seen from above."""
    sx, sy = surf.extent
    nx = max(1, min(MAX_CELLS, int(math.ceil(sx / CELL_METRES))))
    ny = max(1, min(MAX_CELLS, int(math.ceil(sy / CELL_METRES))))
    us = np.linspace(0.0, sx, nx + 1)
    vs = np.linspace(0.0, sy, ny + 1)
    uu, vv = np.meshgrid(us, vs)
    x = surf.origin[0] + uu * surf.axis_u[0] + vv * surf.axis_v[0]
    y = surf.origin[1] + uu * surf.axis_u[1] + vv * surf.axis_v[1]
    verts = np.stack([x, y, np.full_like(x, surf.height)], axis=-1).reshape(-1, 3).astype(np.float32)
    idx = np.arange((nx + 1) * (ny + 1), dtype=np.uint32).reshape(ny + 1, nx + 1)
    a, b, c, d = idx[:-1, :-1], idx[:-1, 1:], idx[1:, 1:], idx[1:, :-1]
    # u x v has z = +1 only when the axes are right-handed (a pure turn): (u, v) -> (c, -s),(s, c): det +1.
    tris = np.stack([a, b, c, a, c, d], axis=-1).reshape(-1).astype(np.uint16)
    return verts, tris


def wave_height(surf: WaterSurface, x: float, y: float, t: float) -> float:
    """The documented surface height at world (x, y) at time ``t`` (the shader's formula, for tests)."""
    return surf.height + WAVE_AMPLITUDE * surf.wave * (math.sin(WAVE_W * t + WAVE_K * x)
                                                       + math.sin(WAVE_W * t + WAVE_K * y))


#: Water meshes (re)built in one frame at most. A block that changes every frame would otherwise rebuild all of
#: its (up to MAX_WATER_BLOCKS) meshes of a few thousand vertices each, every frame; the others keep drawing their
#: previous mesh until their turn.
REBUILDS_PER_FRAME = 4


def pick_rebuilds(stale: Any, limit: int = REBUILDS_PER_FRAME) -> set:
    """Which stale blocks may rebuild this frame: ``stale`` is (index, frame its mesh was built, -1 for none) pairs;
    the blocks never built come first (nothing to draw until they are), then the longest-waiting, at most
    ``limit`` in all."""
    ranked = sorted(stale, key=lambda t: (t[1] >= 0, t[1], t[0]))
    return {index for index, _built in ranked[:max(int(limit), 0)]}
