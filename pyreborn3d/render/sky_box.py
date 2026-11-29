"""Sky box geometry (pure numpy): five faces around the eye, following the original client's layout.

Faces 0 to 3 are the sides (entries of the Sky texture list: front is -y, then +x, +y, -x), face 4
is the top. A side shows only the half above the horizon (the image's upper half), and its lowest
band fades into the fog colour. Vertex layout: float32 x 6 (position, u, v, fog). Positions are for
a box of half-size 1 centred on the eye; scale them by half the far plane.
"""
from __future__ import annotations

from typing import List

import numpy as np

#: Share of the box half-height, above the horizon, that fades into the fog colour.
FOG_BAND = 0.25
SKY_FACES = 5

# (outward direction, direction of the image's left edge seen from inside)
_SIDES = (((0, -1, 0), (-1, 0, 0)), ((1, 0, 0), (0, -1, 0)), ((0, 1, 0), (1, 0, 0)), ((-1, 0, 0), (0, 1, 0)))


def build_sky_faces() -> List[np.ndarray]:
    faces: List[np.ndarray] = []
    for out, left in _SIDES:
        c, lf = np.array(out, dtype=np.float64), np.array(left, dtype=np.float64)
        rows = []
        zs = (1.0, FOG_BAND, 0.0)
        for k in range(2):
            z0, z1 = zs[k], zs[k + 1]
            quad = []
            for i, (side, z) in enumerate(((1, z0), (-1, z0), (-1, z1), (1, z1))):
                pos = c + lf * side + np.array([0, 0, z])
                u = 0.0 if i in (0, 3) else 1.0
                fog = 0.0 if z >= FOG_BAND else 1.0 - z / FOG_BAND
                quad.append([pos[0], pos[1], pos[2], u, 0.5 - z * 0.5, fog])
            rows += [quad[0], quad[1], quad[2], quad[0], quad[2], quad[3]]
        faces.append(np.array(rows, dtype=np.float32))
    top = [(-1, 1), (1, 1), (1, -1), (-1, -1)]
    uv = [(0, 0), (1, 0), (1, 1), (0, 1)]
    quad = [[x, y, 1.0, u, v, 0.0] for (x, y), (u, v) in zip(top, uv)]
    faces.append(np.array([quad[0], quad[1], quad[2], quad[0], quad[2], quad[3]], dtype=np.float32))
    return faces
