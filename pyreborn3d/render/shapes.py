"""Placeholder geometry for objects, and the colour rules for them (pure numpy, no GL)."""
from __future__ import annotations

import colorsys
import zlib
from typing import Optional, Tuple

import numpy as np

#: Edge length of an object's box at unit scale, in world units. A shape's real extent is
#: unknown until shapes are loaded; this just makes a unit-scale object easy to see.
BOX_EXTENT = 2.0
OWN_COLOR = (1.0, 0.55, 0.10)
#: GameObject.flags bit that hides the object.
FLAG_HIDDEN = 0x04

# face: (normal, four corners counter-clockwise seen from outside)
_FACES = (
    ((1, 0, 0), ((1, -1, -1), (1, 1, -1), (1, 1, 1), (1, -1, 1))),
    ((-1, 0, 0), ((-1, 1, -1), (-1, -1, -1), (-1, -1, 1), (-1, 1, 1))),
    ((0, 1, 0), ((1, 1, -1), (-1, 1, -1), (-1, 1, 1), (1, 1, 1))),
    ((0, -1, 0), ((-1, -1, -1), (1, -1, -1), (1, -1, 1), (-1, -1, 1))),
    ((0, 0, 1), ((-1, -1, 1), (1, -1, 1), (1, 1, 1), (-1, 1, 1))),
    ((0, 0, -1), ((-1, 1, -1), (1, 1, -1), (1, -1, -1), (-1, -1, -1))),
)


def box_mesh(extent: float = BOX_EXTENT) -> Tuple[np.ndarray, np.ndarray]:
    """A cube centred on the origin: (float32 (24, 9) pos/normal/colour, uint16 (36,) indices)."""
    verts, idx = [], []
    for n, corners in _FACES:
        base = len(verts)
        for c in corners:
            verts.append([c[0] * extent / 2, c[1] * extent / 2, c[2] * extent / 2, n[0], n[1], n[2], 1, 1, 1])
        idx += [base, base + 1, base + 2, base, base + 2, base + 3]
    return np.array(verts, dtype=np.float32), np.array(idx, dtype=np.uint16)


def shape_color(name: str) -> Tuple[float, float, float]:
    """A stable colour from a name: its CRC picks the hue."""
    hue = (zlib.crc32(name.encode("utf-8", "replace")) & 0xFFFF) / 65536.0
    return colorsys.hsv_to_rgb(hue, 0.55, 0.85)


#: A shape texture this many pixels or more on a side does not load in the real 5.12 client: the part draws
#: untextured white (lab: 1024 draws, 2048 and 4096 fail; third-party/Graal_analysis/torque/live-512-shapes-2026-11-25.md).
SHAPE_TEXTURE_LIMIT = 2048
WHITE = (1.0, 1.0, 1.0)


def part_appearance(color: Tuple[float, float, float], texture_name: str, texture_size: Optional[Tuple[int, int]]
                    ) -> Tuple[Tuple[float, float, float], bool]:
    """(base colour, use the texture) for one shape part, as the real 5.12 client draws .3ds materials (lab):
    a colour-only material draws its diffuse colour; a material that names a texture draws the texture, and
    draws untextured WHITE while the texture is missing, refused or too large; transparency is ignored."""
    if not texture_name:
        return color, False
    if texture_size is None or max(texture_size) >= SHAPE_TEXTURE_LIMIT:
        return WHITE, False
    return color, True


#: Objects the server makes for 2D players seen in a 3D world are named ``G2DPlayer_<account>``. The real 5.12
#: client draws no nickname and no chat over them, from a 2.22 and a 6.03r7 client alike (lab:
#: third-party/Graal_analysis/torque/3d-2d3d-crossview-flags-movetype-512-2026-11-26.md,
#: 3d-6x-2d-client-in-3d-world-151-603r7-2026-11-27.md).
NO_TAG_PREFIX = "G2DPlayer_"


def draws_tag(object_name: str) -> bool:
    """False for an object that carries a 2D player (no name tag, no chat bubble over it)."""
    return not object_name.startswith(NO_TAG_PREFIX)
