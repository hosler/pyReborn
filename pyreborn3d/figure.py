"""The stand-in figure drawn for a player that has no shape, pure geometry (no numpy, GL or glfw).

Our own design (the real client draws whatever shape the server names): a small person built from boxes, one
character height tall, with a front marker (a nose and a lighter chest plate) so facing and turning can be seen.
Local axes: +y is the front, +x the figure's right, +z up, the origin at the feet.
"""
from __future__ import annotations

from typing import List, NamedTuple, Tuple

Vec3 = Tuple[float, float, float]


class Part(NamedTuple):
    """One box of the figure: ``center`` and ``size`` (full edge lengths) in height units, a colour role."""

    center: Vec3
    size: Vec3
    role: str            # "body" (the player's colour), "legs", "skin", "marker"


#: Roles that keep their own colour; "body" takes the player's.
ROLE_COLORS = {"legs": (0.18, 0.20, 0.30), "skin": (0.93, 0.78, 0.62), "marker": (0.98, 0.93, 0.55)}

_PARTS: Tuple[Part, ...] = (
    Part((-0.09, 0.0, 0.225), (0.14, 0.14, 0.45), "legs"),
    Part((0.09, 0.0, 0.225), (0.14, 0.14, 0.45), "legs"),
    Part((0.0, 0.0, 0.65), (0.42, 0.22, 0.40), "body"),
    Part((-0.27, 0.0, 0.64), (0.10, 0.10, 0.36), "body"),
    Part((0.27, 0.0, 0.64), (0.10, 0.10, 0.36), "body"),
    Part((0.0, 0.0, 0.88), (0.22, 0.22, 0.22), "skin"),
    Part((0.0, 0.14, 0.87), (0.07, 0.10, 0.07), "marker"),       # the nose
    Part((0.0, 0.125, 0.68), (0.24, 0.03, 0.22), "marker"),      # the chest plate
)


def figure_parts(height: float) -> List[Part]:
    """The boxes of a figure ``height`` tall, in world units, centred over the feet."""
    h = float(height)
    return [Part(tuple(c * h for c in p.center), tuple(s * h for s in p.size), p.role)  # type: ignore[arg-type]
            for p in _PARTS]
