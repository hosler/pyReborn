"""Placeholder geometry for objects, and the colour rules for them (pure numpy, no GL)."""
from __future__ import annotations

import colorsys
import zlib
from typing import Tuple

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
